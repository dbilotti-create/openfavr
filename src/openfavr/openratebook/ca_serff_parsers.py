"""Real California SERFF rate-manual PDF parsers and 2026 CDI survey calibration."""

from __future__ import annotations

import csv
import re
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from statistics import median
from typing import Any

import pymupdf
from scipy.stats import pearsonr

from ..data_loader import sha256_file
from ..models import q_cent, q_four
from .models import (
    CompiledCarrierFiling,
    CoverageBaseRates,
    FavrInsurancePersona,
    TerritoryRelativities,
)
from .serff_compiler import rate_zip_for_filing
from .store import OpenRatebookStore


CDI_2522A_VEHICLE_SYMBOLS: dict[str, Decimal] = {
    "small_sedan": Decimal("0.94"),
    "medium_sedan": Decimal("1.00"),
    "compact_suv": Decimal("1.02"),
    "midsize_suv": Decimal("1.08"),
    "pickup": Decimal("1.10"),
    "ev": Decimal("1.17"),
}

CDI_2522A_PERSONA = FavrInsurancePersona(
    clean_record=True,
    age_band="35_55",
    annual_miles=10000,
    liability_limits="100/300/50",
    comp_deductible=250,
    coll_deductible=500,
    business_use_endorsement=False,
)

# Relative NAIC California market-share weights among the three parsed carriers
REAL_CA_MARKET_WEIGHTS: dict[str, Decimal] = {
    "IACA-134127792": Decimal("0.42"),  # Auto Club (AAA SoCal)
    "PRGS-133915706": Decimal("0.48"),  # Progressive / United Financial
    "CALC-134469132": Decimal("0.10"),  # California Casualty
}


def parse_sources_checksums(sources_md_path: Path | str) -> dict[str, str]:
    """Parse relative path -> SHA-256 checksum pairs from SOURCES.md."""
    text = Path(sources_md_path).read_text(encoding="utf-8")
    checksums: dict[str, str] = {}
    for line in text.splitlines():
        m = re.match(r"^([0-9a-f]{64})\s+(\S+)$", line.strip())
        if m:
            checksums[m.group(2)] = m.group(1)
    return checksums


def verify_raw_ca_checksums(raw_ca_dir: Path | str, required_files: list[str]) -> dict[str, str]:
    """Verify SHA-256 digests of raw SERFF PDFs and CDI survey CSVs against SOURCES.md."""
    root = Path(raw_ca_dir)
    expected = parse_sources_checksums(root / "SOURCES.md")
    verified: dict[str, str] = {}
    for rel in required_files:
        target = root / rel
        if not target.exists():
            raise FileNotFoundError(f"Required raw CA source missing: {target}")
        if rel not in expected:
            raise KeyError(f"Checksum missing in SOURCES.md for: {rel}")
        actual = sha256_file(target)
        if actual != expected[rel]:
            raise ValueError(f"SHA-256 mismatch for {rel}: expected {expected[rel]}, got {actual}")
        verified[rel] = actual
    return verified


def _parse_aaa_zone_table(page: pymupdf.Page, cols: list[str]) -> dict[str, dict[int, Decimal]]:
    """Parse AAA Table 17 (Frequency) or Table 18 (Severity) using word x-coordinates."""
    words = page.get_text("words")
    lines: dict[int, list[tuple[float, str]]] = defaultdict(list)
    for x0, y0, _x1, _y1, word, *_ in words:
        lines[round(y0 / 4) * 4].append((x0, word))

    col_x: dict[str, float] = {}
    for y in sorted(lines):
        row = sorted(lines[y])
        ws = [w for _, w in row]
        if "BI" in ws and "PD" in ws and "COLL" in ws:
            for x0, w in row:
                if w in cols:
                    col_x[w] = x0
            break

    table: dict[str, dict[int, Decimal]] = {c: {} for c in cols}
    for y in sorted(lines):
        row = sorted(lines[y])
        if row and row[0][1].isdigit() and 1 <= int(row[0][1]) <= 20 and row[0][0] < 170:
            zone = int(row[0][1])
            for x0, w in row[1:]:
                if re.fullmatch(r"\d+\.\d+", w):
                    best_col = min(col_x, key=lambda c: abs(col_x[c] - x0))
                    table[best_col][zone] = Decimal(w)
    return table


def parse_aaa_iaca_134127792(pdf_path: Path | str) -> CompiledCarrierFiling:
    """Parse Auto Club (IACA-134127792, eff. 2025-03-01) SERFF manual exhibit."""
    path = Path(pdf_path)
    doc = pymupdf.open(str(path))
    try:
        # Table 1 Subline Base Rates (p.8)
        t1_lines = [ln.strip() for ln in doc[7].get_text("text").splitlines() if ln.strip()]
        base_map: dict[str, Decimal] = {}
        for idx, tok in enumerate(t1_lines[:-1]):
            if tok in ("BI", "PD", "MED", "COMP", "COLL", "UC", "RR", "UM") and t1_lines[idx + 1].startswith("$"):
                base_map[tok] = Decimal(t1_lines[idx + 1].replace("$", "").replace(",", ""))

        aaa_cols = ["BI", "PD", "MED", "COMP", "COLL", "UC", "RR", "UM"]
        freq_tbl = _parse_aaa_zone_table(doc[33], aaa_cols)
        sev_tbl = _parse_aaa_zone_table(doc[34], aaa_cols)

        zip_to_terr: dict[str, str] = {}
        terr_rels: dict[str, TerritoryRelativities] = {}
        for pno in range(44, 80):
            toks = doc[pno].get_text("text").split()
            i = 0
            while i < len(toks):
                if re.fullmatch(r"9\d{4}", toks[i]) and i + 16 < len(toks) and all(t.isdigit() for t in toks[i + 1 : i + 17]):
                    zc = toks[i]
                    vals = [int(t) for t in toks[i + 1 : i + 17]]
                    # Columns: BI(0), PD(1), MED(2), COMP(3), COLL(4), UC(5), RR(6), UM(7) -> +8 for severity
                    tcode = f"AAA_{vals[0]}_{vals[8]}_{vals[1]}_{vals[9]}_{vals[3]}_{vals[11]}_{vals[4]}_{vals[12]}_{vals[7]}_{vals[15]}"
                    zip_to_terr[zc] = tcode
                    if tcode not in terr_rels:
                        terr_rels[tcode] = TerritoryRelativities(
                            territory_code=tcode,
                            bi=q_four(freq_tbl["BI"].get(vals[0], Decimal("1")) * sev_tbl["BI"].get(vals[8], Decimal("1"))),
                            pd=q_four(freq_tbl["PD"].get(vals[1], Decimal("1")) * sev_tbl["PD"].get(vals[9], Decimal("1"))),
                            comp=q_four(freq_tbl["COMP"].get(vals[3], Decimal("1")) * sev_tbl["COMP"].get(vals[11], Decimal("1"))),
                            coll=q_four(freq_tbl["COLL"].get(vals[4], Decimal("1")) * sev_tbl["COLL"].get(vals[12], Decimal("1"))),
                            um=q_four(freq_tbl["UM"].get(vals[7], Decimal("1")) * sev_tbl["UM"].get(vals[15], Decimal("1"))),
                        )
                    i += 17
                    continue
                i += 1
    finally:
        doc.close()

    return CompiledCarrierFiling(
        filing_id="CA-REAL-IACA-134127792",
        state="CA",
        carrier="Interins Exch of the Automobile Club (AAA)",
        serff_tracking_number="IACA-134127792",
        effective_date="2025-03-01",
        source_type="serff_pdf",
        source_sha256=sha256_file(path),
        market_share_weight=REAL_CA_MARKET_WEIGHTS["IACA-134127792"],
        persona=CDI_2522A_PERSONA,
        base_rates=CoverageBaseRates(
            bi=base_map["BI"],
            pd=base_map["PD"],
            coll=base_map["COLL"],
            comp=base_map["COMP"],
            um=base_map["UM"],
        ),
        vehicle_class_symbols=dict(CDI_2522A_VEHICLE_SYMBOLS),
        zip_to_territory=zip_to_terr,
        territory_relativities=terr_rels,
    )


def _parse_calc_p57(text: str) -> tuple[dict[str, dict[int, Decimal]], dict[str, dict[int, Decimal]]]:
    parts = text.split("TABLE 29B")
    cols = ["BI", "PD", "MED", "UM", "UMPD", "CMP", "COL"]
    out: list[dict[str, dict[int, Decimal]]] = []
    for part in parts[:2]:
        tbl: dict[str, dict[int, Decimal]] = {c: {} for c in cols}
        toks = part.split()
        i = 0
        while i < len(toks):
            if toks[i].isdigit() and 1 <= int(toks[i]) <= 20 and i + 7 < len(toks):
                row_vals = toks[i + 1 : i + 8]
                if all(v == "-" or re.fullmatch(r"\d+\.\d+", v) for v in row_vals):
                    band = int(toks[i])
                    for col, val in zip(cols, row_vals):
                        if val != "-":
                            tbl[col][band] = Decimal(val)
                    i += 8
                    continue
            i += 1
        out.append(tbl)
    return out[0], out[1]


def parse_calc_134469132(
    pdf_path: Path | str, revised_base_pdf_path: Path | str | None = None
) -> CompiledCarrierFiling:
    """Parse California Casualty (CALC-134469132, eff. 2026-04-01) SERFF manual exhibit."""
    path = Path(pdf_path)
    doc = pymupdf.open(str(path))
    try:
        # Table 1 Education base rate (p.28 in combined manual, or standalone revised p.40)
        base_doc = pymupdf.open(str(revised_base_pdf_path)) if revised_base_pdf_path else None
        try:
            base_text = base_doc[0].get_text("text") if base_doc else doc[27].get_text("text")
        finally:
            if base_doc:
                base_doc.close()

        m_edu = re.search(
            r"Education\s+(\d+\.\d+)\s+(\d+\.\d+)\s+(\d+\.\d+)\s+(\d+\.\d+)\s+(\d+\.\d+)\s+(\d+\.\d+)\s+(\d+\.\d+)",
            base_text,
        )
        if not m_edu:
            raise ValueError("Could not parse Education base rate row from California Casualty Table 1")
        base_rates = CoverageBaseRates(
            bi=Decimal(m_edu.group(1)),
            pd=Decimal(m_edu.group(2)),
            um=Decimal(m_edu.group(4)),
            comp=Decimal(m_edu.group(6)),
            coll=Decimal(m_edu.group(7)),
        )

        freq_tbl, sev_tbl = _parse_calc_p57(doc[56].get_text("text"))

        zip_to_terr: dict[str, str] = {}
        terr_rels: dict[str, TerritoryRelativities] = {}
        pair_pat = r"\s+".join([r"(\d{1,2})\s*/\s*(\d{1,2})"] * 7)
        full_pat = re.compile(rf"(9\d{{4}})\s+{pair_pat}")
        for pno in range(62, 81):
            for m in full_pat.finditer(doc[pno].get_text("text")):
                zc = m.group(1)
                vals = [int(m.group(k)) for k in range(2, 16)]
                # Order: BI(0,1), PD(2,3), MP(4,5), UMBI(6,7), UMPD(8,9), COMP(10,11), COLL(12,13)
                tcode = f"CALC_{vals[0]}_{vals[1]}_{vals[2]}_{vals[3]}_{vals[10]}_{vals[11]}_{vals[12]}_{vals[13]}_{vals[6]}_{vals[7]}"
                zip_to_terr[zc] = tcode
                if tcode not in terr_rels:
                    terr_rels[tcode] = TerritoryRelativities(
                        territory_code=tcode,
                        bi=q_four(freq_tbl["BI"].get(vals[0], Decimal("1")) * sev_tbl["BI"].get(vals[1], Decimal("1"))),
                        pd=q_four(freq_tbl["PD"].get(vals[2], Decimal("1")) * sev_tbl["PD"].get(vals[3], Decimal("1"))),
                        um=q_four(freq_tbl["UM"].get(vals[6], Decimal("1")) * sev_tbl["UM"].get(vals[7], Decimal("1"))),
                        comp=q_four(freq_tbl["CMP"].get(vals[10], Decimal("1")) * sev_tbl["CMP"].get(vals[11], Decimal("1"))),
                        coll=q_four(freq_tbl["COL"].get(vals[12], Decimal("1")) * sev_tbl["COL"].get(vals[13], Decimal("1"))),
                    )
    finally:
        doc.close()

    return CompiledCarrierFiling(
        filing_id="CA-REAL-CALC-134469132",
        state="CA",
        carrier="California Casualty Ind Exch",
        serff_tracking_number="CALC-134469132",
        effective_date="2026-04-01",
        source_type="serff_pdf",
        source_sha256=sha256_file(path),
        market_share_weight=REAL_CA_MARKET_WEIGHTS["CALC-134469132"],
        persona=CDI_2522A_PERSONA,
        base_rates=base_rates,
        vehicle_class_symbols=dict(CDI_2522A_VEHICLE_SYMBOLS),
        zip_to_territory=zip_to_terr,
        territory_relativities=terr_rels,
    )


def _parse_prgs_p13(text: str) -> tuple[dict[str, dict[int, Decimal]], dict[str, dict[int, Decimal]]]:
    idx_sev = text.find("\nSeverity\n")
    parts = [text[:idx_sev], text[idx_sev:]]
    cols = ["BI", "PD", "UMBI", "COMP", "COLL", "MED", "UMPD", "LOAN"]
    out: list[dict[str, dict[int, Decimal]]] = []
    for part in parts:
        tbl: dict[str, dict[int, Decimal]] = {c: {} for c in cols}
        toks = part.split()
        i = 0
        while i < len(toks):
            if toks[i].isdigit() and 1 <= int(toks[i]) <= 20 and i + 8 < len(toks):
                row_vals = toks[i + 1 : i + 9]
                if all(re.fullmatch(r"\d+\.\d+", v) for v in row_vals):
                    band = int(toks[i])
                    for col, val in zip(cols, row_vals):
                        tbl[col][band] = Decimal(val)
                    i += 9
                    continue
            i += 1
        out.append(tbl)
    return out[0], out[1]


def parse_prgs_133915706(pdf_path: Path | str) -> CompiledCarrierFiling:
    """Parse Progressive / United Financial (PRGS-133915706, eff. 2025-01-24) SERFF manual exhibit."""
    path = Path(pdf_path)
    doc = pymupdf.open(str(path))
    try:
        # Exhibit 2 Regular Program 6-month base rates (p.3), annualized x2
        p3_lines = [ln.strip() for ln in doc[2].get_text("text").splitlines() if ln.strip()]
        base_map: dict[str, Decimal] = {}
        for idx, tok in enumerate(p3_lines[:-1]):
            if tok in ("Bodily Injury", "Property Damage", "UM BI", "Comprehensive", "Collision"):
                val = Decimal(p3_lines[idx + 1].replace(",", "")) * Decimal("2")
                base_map[tok] = val

        freq_tbl, sev_tbl = _parse_prgs_p13(doc[12].get_text("text"))

        zip_to_terr: dict[str, str] = {}
        terr_rels: dict[str, TerritoryRelativities] = {}
        for pno in range(357, 391):
            toks = doc[pno].get_text("text").split()
            i = 0
            while i < len(toks):
                if re.fullmatch(r"9\d{4}", toks[i]) and i + 12 < len(toks) and all(t.isdigit() for t in toks[i + 1 : i + 13]):
                    zc = toks[i]
                    vals = [int(t) for t in toks[i + 1 : i + 13]]
                    # Order: BI(0,1), PD(2,3), UMBI(4,5), MED(6,7), COMP(8,9), COLL(10,11)
                    tcode = f"PRGS_{vals[0]}_{vals[1]}_{vals[2]}_{vals[3]}_{vals[8]}_{vals[9]}_{vals[10]}_{vals[11]}_{vals[4]}_{vals[5]}"
                    zip_to_terr[zc] = tcode
                    if tcode not in terr_rels:
                        terr_rels[tcode] = TerritoryRelativities(
                            territory_code=tcode,
                            bi=q_four(freq_tbl["BI"].get(vals[0], Decimal("1")) * sev_tbl["BI"].get(vals[1], Decimal("1"))),
                            pd=q_four(freq_tbl["PD"].get(vals[2], Decimal("1")) * sev_tbl["PD"].get(vals[3], Decimal("1"))),
                            um=q_four(freq_tbl["UMBI"].get(vals[4], Decimal("1")) * sev_tbl["UMBI"].get(vals[5], Decimal("1"))),
                            comp=q_four(freq_tbl["COMP"].get(vals[8], Decimal("1")) * sev_tbl["COMP"].get(vals[9], Decimal("1"))),
                            coll=q_four(freq_tbl["COLL"].get(vals[10], Decimal("1")) * sev_tbl["COLL"].get(vals[11], Decimal("1"))),
                        )
                    i += 13
                    continue
                i += 1
    finally:
        doc.close()

    return CompiledCarrierFiling(
        filing_id="CA-REAL-PRGS-133915706",
        state="CA",
        carrier="United Financial Cas Co",
        serff_tracking_number="PRGS-133915706",
        effective_date="2025-01-24",
        source_type="serff_pdf",
        source_sha256=sha256_file(path),
        market_share_weight=REAL_CA_MARKET_WEIGHTS["PRGS-133915706"],
        persona=CDI_2522A_PERSONA,
        base_rates=CoverageBaseRates(
            bi=base_map["Bodily Injury"],
            pd=base_map["Property Damage"],
            um=base_map["UM BI"],
            comp=base_map["Comprehensive"],
            coll=base_map["Collision"],
        ),
        vehicle_class_symbols=dict(CDI_2522A_VEHICLE_SYMBOLS),
        zip_to_territory=zip_to_terr,
        territory_relativities=terr_rels,
    )


def calibrate_filings_to_cdi_2026(
    filings: list[CompiledCarrierFiling],
    cdi_explicit_csv: Path | str,
) -> dict[str, Any]:
    """Calibrate real SERFF filings to Jan 2026 CDI profile 2522A_V1 and compute strict LOOCV metrics."""
    with Path(cdi_explicit_csv).open("r", encoding="utf-8", newline="") as fh:
        cdi_rows = list(csv.DictReader(fh))

    by_zip_carrier: dict[str, dict[str, float]] = defaultdict(dict)
    by_zip_all: dict[str, list[float]] = defaultdict(list)
    for r in cdi_rows:
        zc = r["zip_code"].strip().zfill(5)
        prem = float(r["annual_premium"])
        by_zip_carrier[zc][r["carrier"].strip()] = prem
        by_zip_all[zc].append(prem)

    zips10 = sorted(by_zip_all.keys())
    carrier_loocv: dict[str, dict[str, Any]] = {}

    # Compute per-carrier metrics AND strictly nested out-of-fold composite LOOCV BEFORE scaling base_rates (#38)
    raw_by_carrier: dict[str, dict[str, float]] = {}
    full_scalars: dict[str, Decimal] = {}
    for filing in filings:
        raw_map = {z: float(rate_zip_for_filing(filing, z, "medium_sedan").annual_premium) for z in zips10}
        raw_by_carrier[filing.serff_tracking_number] = raw_map
        xs = [raw_map[z] for z in zips10 if filing.carrier in by_zip_carrier[z]]
        ys = [by_zip_carrier[z][filing.carrier] for z in zips10 if filing.carrier in by_zip_carrier[z]]
        r_val = float(pearsonr(xs, ys).statistic)
        apes: list[float] = []
        for i in range(len(xs)):
            scale_loo = sum(ys[j] / xs[j] for j in range(len(xs)) if j != i) / (len(xs) - 1)
            apes.append(abs((xs[i] * scale_loo) - ys[i]) / ys[i] * 100.0)
        full_scalar = Decimal(str(round(median(y / x for x, y in zip(xs, ys)), 6)))
        full_scalars[filing.serff_tracking_number] = full_scalar

        carrier_loocv[filing.serff_tracking_number] = {
            "carrier": filing.carrier,
            "zip_count": len(filing.zip_to_territory),
            "cdi_matched_zips": len(xs),
            "pearson_r": round(r_val, 4),
            "loocv_median_ape_pct": round(median(apes), 2),
            "loocv_max_ape_pct": round(max(apes), 2),
            "profile_scalar": str(full_scalar),
        }

    # Strictly nested LOOCV for 3-carrier composite vs 48-carrier 2026 CDI market median:
    # For each held-out ZIP i, refit every carrier's scalar strictly on train_zips (j != i)
    mkt_y_map = {z: median(by_zip_all[z]) for z in zips10}
    total_w = sum(float(f.market_share_weight) for f in filings)
    comp_apes: list[float] = []
    held_predictions: dict[str, float] = {}
    for i, held_z in enumerate(zips10):
        train_zips = [z for idx, z in enumerate(zips10) if idx != i]
        fold_scalars: dict[str, float] = {}
        for filing in filings:
            ratios = [
                by_zip_carrier[tz][filing.carrier] / raw_by_carrier[filing.serff_tracking_number][tz]
                for tz in train_zips
                if filing.carrier in by_zip_carrier[tz]
            ]
            fold_scalars[filing.serff_tracking_number] = sum(ratios) / len(ratios)

        def _fold_comp_val(zc: str) -> float:
            wsum = sum(
                raw_by_carrier[f.serff_tracking_number][zc]
                * fold_scalars[f.serff_tracking_number]
                * float(f.market_share_weight)
                for f in filings
            )
            return wsum / total_w

        scale_loo = sum(mkt_y_map[tz] / _fold_comp_val(tz) for tz in train_zips) / len(train_zips)
        pred_held = _fold_comp_val(held_z) * scale_loo
        held_predictions[held_z] = pred_held
        comp_apes.append(abs(pred_held - mkt_y_map[held_z]) / mkt_y_map[held_z] * 100.0)

    # Apply final production fit to filing.base_rates after out-of-fold validation
    for filing in filings:
        full_scalar = full_scalars[filing.serff_tracking_number]
        filing.base_rates = CoverageBaseRates(
            bi=q_cent(filing.base_rates.bi * full_scalar),
            pd=q_cent(filing.base_rates.pd * full_scalar),
            coll=q_cent(filing.base_rates.coll * full_scalar),
            comp=q_cent(filing.base_rates.comp * full_scalar),
            um=q_cent(filing.base_rates.um * full_scalar),
        )

    comp_xs = [
        sum(
            float(rate_zip_for_filing(f, z, "medium_sedan").annual_premium) * float(f.market_share_weight)
            for f in filings
        ) / total_w
        for z in zips10
    ]
    mkt_ys = [mkt_y_map[z] for z in zips10]
    r_comp = float(pearsonr(comp_xs, mkt_ys).statistic)

    return {
        "carriers": carrier_loocv,
        "composite_vs_cdi_48carrier_median": {
            "explicit_zip_count": len(zips10),
            "pearson_r": round(r_comp, 4),
            "loocv_median_ape_pct": round(median(comp_apes), 2),
            "loocv_max_ape_pct": round(max(comp_apes), 2),
            "nested_loocv_predictions": {k: round(v, 2) for k, v in held_predictions.items()},
        },
    }


def extract_prgs_favr_profile_uplift(pdf_path: Path | str) -> dict[str, Decimal]:
    """Extract PRGS-133915706 filed annual-mileage (9k->20k) + Business Use (1.20) coverage factors."""
    doc = pymupdf.open(str(pdf_path))
    try:
        p6 = doc[5].get_text("text")
        p14 = doc[13].get_text("text")
    finally:
        doc.close()

    def _row_after(label: str) -> list[Decimal]:
        m = re.search(
            re.escape(label) + r"\s+" + r"\s+".join([r"(\d+\.\d+)"] * 7),
            p6,
        )
        if not m:
            raise ValueError(f"Missing PRGS p.6 mileage row: {label}")
        return [Decimal(m.group(i)) for i in range(1, 8)]

    m_9k = _row_after("9000 ... 9499")
    m_20k = _row_after("19500 ... 20999")
    m_biz = re.search(r"Business Use\s+(\d+\.\d+)", p14)
    if not m_biz:
        raise ValueError("Missing PRGS p.14 Business Use factor")
    biz_mult = Decimal(m_biz.group(1))

    # Columns on PRGS p.6: BI(0), PD(1), UMBI(2), COMP(3), COLL(4)
    return {
        "bi": q_four((m_20k[0] / m_9k[0]) * biz_mult),
        "pd": q_four((m_20k[1] / m_9k[1]) * biz_mult),
        "um": q_four((m_20k[2] / m_9k[2]) * biz_mult),
        "comp": q_four((m_20k[3] / m_9k[3]) * biz_mult),
        "coll": q_four((m_20k[4] / m_9k[4]) * biz_mult),
    }


def extract_calc_favr_profile_uplift(pdf_path: Path | str) -> dict[str, Decimal]:
    """Extract CALC-134469132 Table 15 (Short Commute->Business) + Table 16 (9k->20k) factors."""
    doc = pymupdf.open(str(pdf_path))
    try:
        p46 = doc[45].get_text("text")
    finally:
        doc.close()

    def _row7(pattern: str) -> list[Decimal]:
        m = re.search(pattern + r"\s+" + r"\s+".join([r"(\d+\.\d+)"] * 7), p46)
        if not m:
            raise ValueError(f"Missing CALC p.46 row: {pattern}")
        return [Decimal(m.group(i)) for i in range(1, 8)]

    u_commute = _row7(r"Short Commute")
    u_biz = _row7(r"Business")
    m_9k = _row7(r"9,000")
    m_20k = _row7(r"20,000")

    # Columns on CALC p.46: BI(0), PD(1), MED(2), UM(3), UMPD(4), CMP(5), COL(6)
    return {
        "bi": q_four((u_biz[0] / u_commute[0]) * (m_20k[0] / m_9k[0])),
        "pd": q_four((u_biz[1] / u_commute[1]) * (m_20k[1] / m_9k[1])),
        "um": q_four((u_biz[3] / u_commute[3]) * (m_20k[3] / m_9k[3])),
        "comp": q_four((u_biz[5] / u_commute[5]) * (m_20k[5] / m_9k[5])),
        "coll": q_four((u_biz[6] / u_commute[6]) * (m_20k[6] / m_9k[6])),
    }


def extract_aaa_favr_profile_uplift(pdf_path: Path | str) -> dict[str, Decimal]:
    """Extract AAA IACA-134127792 Table 7 (7,501-10,000 -> 17,501-20,000) odometer-verified factors."""
    doc = pymupdf.open(str(pdf_path))
    try:
        p16 = ""
        for page in doc:
            txt = page.get_text("text")
            if "Rating Table 7" in txt:
                p16 = txt
                break
    finally:
        doc.close()

    if not p16:
        raise ValueError("Missing AAA Rating Table 7")

    def _row8(band_label: str) -> list[Decimal]:
        m = re.search(
            re.escape(band_label) + r"\s+Y\s+" + r"\s+".join([r"(\d+\.\d+)"] * 8),
            p16,
        )
        if not m:
            raise ValueError(f"Missing AAA Table 7 row: {band_label}")
        return [Decimal(m.group(i)) for i in range(1, 9)]

    m_10k = _row8("7,501-10,000")
    m_20k = _row8("17,501-20,000")

    # Columns on AAA Table 7: BI(0), PD(1), MED(2), COMP(3), COLL(4), UC(5), RR(6), UM(7)
    return {
        "bi": q_four(m_20k[0] / m_10k[0]),
        "pd": q_four(m_20k[1] / m_10k[1]),
        "comp": q_four(m_20k[3] / m_10k[3]),
        "coll": q_four(m_20k[4] / m_10k[4]),
        "um": q_four(m_20k[7] / m_10k[7]),
    }


def build_scf_zcta_adjacency(all_zips: list[str]) -> dict[str, list[str]]:
    """Build 3-digit SCF prefix neighbor adjacency across California ZIPs for spatial continuity checks."""
    by_scf: dict[str, list[str]] = defaultdict(list)
    for zc in sorted(set(all_zips)):
        by_scf[zc[:3]].append(zc)
    adj: dict[str, list[str]] = {}
    for _scf, zips in by_scf.items():
        for zc in zips:
            others = [oz for oz in zips if oz != zc]
            if others:
                adj[zc] = others[:8]
    return adj


def build_real_ca_openratebook_db(
    raw_ca_dir: Path | str,
    output_db_path: Path | str,
    profile_mode: str = "cdi_2522a_commute_10k",
) -> dict[str, Any]:
    """Verify checksums, parse 3 real CA SERFF manuals, calibrate to 2026 CDI, and write SQLite DB."""
    root = Path(raw_ca_dir)
    required_files = [
        "manuals/auto-club-IACA-134127792-pp70-164.pdf",
        "manuals/california-casualty-CALC-134469132-pp1047-1127.pdf",
        "manuals/california-casualty-CALC-134469132-pp40-40.pdf",
        "manuals/progressive-united-financial-PRGS-133915706-pp452-844.pdf",
        "survey/cdi-2026-standard-2522A-explicit-zips.csv",
    ]
    checksums = verify_raw_ca_checksums(root, required_files)

    f_aaa = parse_aaa_iaca_134127792(root / required_files[0])
    f_calc = parse_calc_134469132(root / required_files[1], revised_base_pdf_path=root / required_files[2])
    f_prgs = parse_prgs_133915706(root / required_files[3])
    filings = [f_aaa, f_calc, f_prgs]

    cal_metrics = calibrate_filings_to_cdi_2026(filings, root / required_files[4])

    favr_uplifts: dict[str, dict[str, str]] = {}
    if profile_mode == "favr_business_20k":
        u_aaa = extract_aaa_favr_profile_uplift(root / required_files[0])
        u_calc = extract_calc_favr_profile_uplift(root / required_files[1])
        u_prgs = extract_prgs_favr_profile_uplift(root / required_files[3])
        for filing, upl in [(f_aaa, u_aaa), (f_calc, u_calc), (f_prgs, u_prgs)]:
            filing.base_rates = CoverageBaseRates(
                bi=q_cent(filing.base_rates.bi * upl["bi"]),
                pd=q_cent(filing.base_rates.pd * upl["pd"]),
                coll=q_cent(filing.base_rates.coll * upl["coll"]),
                comp=q_cent(filing.base_rates.comp * upl["comp"]),
                um=q_cent(filing.base_rates.um * upl["um"]),
            )
            filing.persona = FavrInsurancePersona(
                clean_record=True,
                age_band="35_55",
                annual_miles=20000,
                liability_limits="100/300/50",
                comp_deductible=250,
                coll_deductible=500,
                business_use_endorsement=True,
            )
            favr_uplifts[filing.serff_tracking_number] = {k: str(v) for k, v in upl.items()}
    elif profile_mode != "cdi_2522a_commute_10k":
        raise ValueError(f"Unsupported profile_mode: {profile_mode}")

    db_path = Path(output_db_path)
    store = OpenRatebookStore(db_path)
    all_zips = sorted({z for f in filings for z in f.zip_to_territory})
    total_rows = store.replace_state_data("CA", filings, build_scf_zcta_adjacency(all_zips))

    sample_quotes: dict[str, str] = {}
    for zc in ["94107", "90012", "90210", "92879", "92105", "95111", "95814", "96001"]:
        res = store.lookup_zip("CA", zc, "compact_suv")
        if res:
            sample_quotes[zc] = str(res.annual_premium)

    return {
        "db_path": str(db_path),
        "profile_mode": profile_mode,
        "checksums_verified": checksums,
        "unique_ca_zips": len(all_zips),
        "total_zip_class_rows": total_rows,
        "calibration_and_loocv": cal_metrics,
        "favr_profile_uplift_factors": favr_uplifts,
        "sample_compact_suv_premiums": sample_quotes,
    }

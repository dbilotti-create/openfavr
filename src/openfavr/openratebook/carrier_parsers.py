"""Reusable multi-state SERFF carrier-family PDF parsers (Path B1)."""

from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path
from statistics import median
from typing import Any, Literal

import pymupdf

from ..data_loader import sha256_file
from ..models import q_cent, q_four
from ..zip_geo import UsZipGeoIndex
from .models import (
    CompiledCarrierFiling,
    CoverageBaseRates,
    TerritoryRelativities,
    WorkedExample,
)


CarrierFamily = Literal["auto", "progressive", "geico", "state_farm", "allstate_travelers"]
FilingSourceType = Literal["serff_pdf", "state_doi_survey", "synthetic_serff_pdf_fixture"]

TOP_10_FLEET_STATES: tuple[str, ...] = (
    "TX", "FL", "NY", "IL", "NJ", "PA", "GA", "OH", "NC", "WA",
)

DEFAULT_VEHICLE_SYMBOLS: dict[str, Decimal] = {
    "small_sedan": Decimal("0.92"),
    "medium_sedan": Decimal("0.98"),
    "compact_suv": Decimal("1.00"),
    "midsize_suv": Decimal("1.06"),
    "pickup": Decimal("1.08"),
    "ev": Decimal("1.15"),
}

CARRIER_PARSERS_CATALOG: list[dict[str, Any]] = [
    {
        "family": "progressive",
        "carriers": ["Progressive", "Progressive Direct", "Progressive Specialty", "United Financial"],
        "structure": "Statewide coverage base rates x ZIP-direct 5-coverage territory factor table",
        "supports_pip_folding": True,
    },
    {
        "family": "geico",
        "carriers": ["GEICO", "GEICO Indemnity", "GEICO General", "Government Employees Insurance"],
        "structure": "Statewide coverage base rates x numbered territory relativities + ZIP/range crosswalk",
        "supports_pip_folding": True,
    },
    {
        "family": "state_farm",
        "carriers": ["State Farm", "State Farm Mutual", "State Farm Fire and Casualty"],
        "structure": "Direct dollar base rates per territory zone + ZIP/range crosswalk (normalized to base x mult)",
        "supports_pip_folding": True,
    },
    {
        "family": "allstate_travelers",
        "carriers": ["Allstate", "Allstate Fire & Casualty", "Travelers", "Travelers Indemnity"],
        "structure": "Statewide base rates x geographic rating tier/band factor matrix + ZIP assignment",
        "supports_pip_folding": True,
    },
]


def _extract_pdf_text(pdf_path: Path | str) -> tuple[str, str]:
    p = Path(pdf_path)
    digest = sha256_file(p)
    doc = pymupdf.open(str(p))
    try:
        text = "\n".join(page.get_text("text") for page in doc)
    finally:
        doc.close()
    return text, digest


def detect_carrier_family(text: str) -> str:
    """Detect which reusable carrier SERFF layout generated the manual text."""
    low = text.lower()
    if "terr_base" in low or "state farm" in low:
        return "state_farm"
    if "tier_zips" in low or "allstate" in low or "travelers" in low:
        return "allstate_travelers"
    if "terr_zips" in low or "geico" in low:
        return "geico"
    if "zip_factor" in low or "progressive" in low or "united financial" in low:
        return "progressive"
    raise ValueError("Unable to auto-detect carrier SERFF family from PDF text; specify carrier_family explicitly.")


def expand_zip_expression(
    expr: str,
    *,
    state: str = "",
    zip_geo: UsZipGeoIndex | None = None,
) -> list[str]:
    """Expand lists and hyphenated ranges (e.g. '75201-75206, 75219') into ordered 5-digit ZIPs."""
    st = state.strip().upper()
    out: list[str] = []
    seen: set[str] = set()
    for token in re.split(r"[\s,;]+", expr.strip()):
        if not token:
            continue
        m_range = re.fullmatch(r"(\d{5})-(\d{5})", token)
        if m_range:
            lo, hi = int(m_range.group(1)), int(m_range.group(2))
            if hi < lo or (hi - lo) > 2000:
                continue
            for num in range(lo, hi + 1):
                zc = f"{num:05d}"
                if zip_geo is not None and st:
                    rec = zip_geo.records.get(zc)
                    if rec is None or rec.state != st:
                        continue
                if zc not in seen:
                    seen.add(zc)
                    out.append(zc)
        elif re.fullmatch(r"\d{5}", token):
            if token not in seen:
                seen.add(token)
                out.append(token)
    return out


def extract_serff_header_meta(
    text: str,
    *,
    state: str,
    default_carrier: str,
) -> dict[str, Any]:
    """Extract carrier name, SERFF tracking ID, effective date, weight, symbols, and worked examples."""
    st = state.strip().upper()

    def _find(pattern: str, default: str = "") -> str:
        m = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
        return m.group(1).strip() if m else default

    carrier = _find(r"(?:CARRIER|COMPANY|INSURER)\s*[:=]\s*(.+)", "")
    serff = _find(
        r"(?:SERFF(?:_TRACKING_NUMBER|\s*Tracking\s*(?:Number|No\.?|#)))\s*[:=]\s*([A-Z0-9\-]+)",
        "",
    )
    eff = _find(r"(?:EFFECTIVE(?:_DATE|\s*Date))\s*[:=]\s*([0-9]{4}-[0-9]{2}-[0-9]{2})", "")
    weight_raw = _find(r"(?:MARKET_SHARE_WEIGHT|MARKET\s*SHARE)\s*[:=]\s*([0-9.]+)", "")
    filing_id = _find(r"FILING_ID\s*[:=]\s*([A-Z0-9\-_]+)", "")

    metadata_inferred: list[str] = []
    if not carrier:
        carrier = default_carrier
        metadata_inferred.append("carrier")
    if not serff:
        serff = "UNKNOWN"
        metadata_inferred.append("serff_tracking_number")
    if not eff:
        eff = ""
        metadata_inferred.append("effective_date")
    if not weight_raw:
        weight_raw = "0.00"
        metadata_inferred.append("market_share_weight")
    if not filing_id:
        filing_id = f"{st}-{serff}" if serff != "UNKNOWN" else f"{st}-UNIDENTIFIED"
        metadata_inferred.append("filing_id")

    symbols = dict(DEFAULT_VEHICLE_SYMBOLS)
    for m_sym in re.finditer(r"SYMBOL\s+([a-z0-9_]+)\s*=\s*([0-9.]+)", text, re.IGNORECASE):
        symbols[m_sym.group(1).lower()] = Decimal(m_sym.group(2))

    worked_examples: list[WorkedExample] = []
    for m_ex in re.finditer(
        r"WORKED_EXAMPLE\s+(\d{5})\s+([a-z0-9_]+)\s+\$?([0-9,]+(?:\.[0-9]{2})?)(?:\s*\|\s*(.*))?$",
        text,
        re.IGNORECASE | re.MULTILINE,
    ):
        worked_examples.append(
            WorkedExample(
                zip_code=m_ex.group(1),
                vehicle_class=m_ex.group(2).lower(),
                expected_annual_premium=q_cent(Decimal(m_ex.group(3).replace(",", ""))),
                description=(m_ex.group(4) or "").strip(),
            )
        )

    return {
        "filing_id": filing_id,
        "state": st,
        "carrier": carrier,
        "serff_tracking_number": serff,
        "effective_date": eff,
        "market_share_weight": Decimal(weight_raw),
        "symbols": symbols,
        "worked_examples": worked_examples,
        "metadata_inferred": metadata_inferred,
    }


def _parse_kv_coverages(line_or_block: str, *, fold_pip_into_bi: bool = True) -> dict[str, Decimal]:
    vals: dict[str, Decimal] = {}
    for cov in ("BI", "PD", "COLL", "COMP", "UM", "PIP"):
        m = re.search(rf"\b{cov}\s*=\s*\$?([0-9,]+(?:\.[0-9]+)?)", line_or_block, re.IGNORECASE)
        if m:
            vals[cov.lower()] = Decimal(m.group(1).replace(",", ""))
    if fold_pip_into_bi and "pip" in vals and "bi" in vals:
        vals["bi"] = vals["bi"] + vals["pip"]
    return vals


def parse_coverage_base_rates(text: str) -> CoverageBaseRates:
    """Parse statewide BI/PD/COLL/COMP/UM base rates (folding optional no-fault PIP into BI)."""
    for line in text.splitlines():
        if "BI=" in line.upper() and "PD=" in line.upper() and "COLL=" in line.upper():
            # Skip TERR_BASE or ZIP_FACTOR lines when extracting statewide base row
            up = line.strip().upper()
            if up.startswith(("TERR_BASE", "ZIP_FACTOR", "TERRITORY", "TIER ")):
                continue
            vals = _parse_kv_coverages(line, fold_pip_into_bi=True)
            if {"bi", "pd", "coll", "comp", "um"}.issubset(vals):
                return CoverageBaseRates(
                    bi=q_cent(vals["bi"]),
                    pd=q_cent(vals["pd"]),
                    coll=q_cent(vals["coll"]),
                    comp=q_cent(vals["comp"]),
                    um=q_cent(vals["um"]),
                )
    raise ValueError("Missing statewide coverage base rates (BI/PD/COLL/COMP/UM) in SERFF PDF text")


def _parse_crosswalk_lines(text: str, prefix: str, *, state: str, zip_geo: UsZipGeoIndex | None) -> dict[str, str]:
    zip_to_group: dict[str, str] = {}
    pat = re.compile(rf"^{prefix}\s+([A-Za-z0-9_\-]+)\s*[:=]\s*(.+)$", re.IGNORECASE | re.MULTILINE)
    for m in pat.finditer(text):
        grp = m.group(1).strip()
        for zc in expand_zip_expression(m.group(2), state=state, zip_geo=zip_geo):
            zip_to_group[zc] = grp
    # Also allow explicit 'ZIP <zip> -> <group>' lines
    for m_map in re.finditer(r"^ZIP\s+(\d{5})\s*->\s*([A-Za-z0-9_\-]+)$", text, re.IGNORECASE | re.MULTILINE):
        zip_to_group[m_map.group(1)] = m_map.group(2).strip()
    return zip_to_group


def parse_progressive_serff_pdf(
    pdf_path: Path | str,
    *,
    state: str,
    source_type: FilingSourceType = "serff_pdf",
    zip_geo: UsZipGeoIndex | None = None,
) -> CompiledCarrierFiling:
    """Parse Progressive-style ZIP-direct coverage territory factors from a SERFF PDF."""
    del zip_geo
    text, digest = _extract_pdf_text(pdf_path)
    meta = extract_serff_header_meta(text, state=state, default_carrier="Progressive")
    base = parse_coverage_base_rates(text)

    zip_to_terr: dict[str, str] = {}
    terr_rels: dict[str, TerritoryRelativities] = {}

    pat_kv = re.compile(r"^ZIP_FACTOR\s+(\d{5})\s+(.+)$", re.IGNORECASE | re.MULTILINE)
    for m in pat_kv.finditer(text):
        zc = m.group(1)
        covs = _parse_kv_coverages(m.group(2), fold_pip_into_bi=False)
        tcode = f"Z{zc}"
        zip_to_terr[zc] = tcode
        terr_rels[tcode] = TerritoryRelativities(
            territory_code=tcode,
            bi=q_four(covs["bi"]),
            pd=q_four(covs["pd"]),
            coll=q_four(covs["coll"]),
            comp=q_four(covs["comp"]),
            um=q_four(covs["um"]),
        )

    pat_cols = re.compile(
        r"^(\d{5})\s+([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)$",
        re.MULTILINE,
    )
    for m in pat_cols.finditer(text):
        zc = m.group(1)
        if zc in zip_to_terr:
            continue
        tcode = f"Z{zc}"
        zip_to_terr[zc] = tcode
        terr_rels[tcode] = TerritoryRelativities(
            territory_code=tcode,
            bi=q_four(Decimal(m.group(2))),
            pd=q_four(Decimal(m.group(3))),
            coll=q_four(Decimal(m.group(4))),
            comp=q_four(Decimal(m.group(5))),
            um=q_four(Decimal(m.group(6))),
        )

    if not zip_to_terr:
        raise ValueError(f"Progressive SERFF parser extracted 0 ZIP factor rows from {pdf_path}")

    return CompiledCarrierFiling(
        filing_id=meta["filing_id"],
        state=meta["state"],
        carrier=meta["carrier"],
        serff_tracking_number=meta["serff_tracking_number"],
        effective_date=meta["effective_date"],
        source_type=source_type,
        source_sha256=digest,
        market_share_weight=meta["market_share_weight"],
        base_rates=base,
        vehicle_class_symbols=meta["symbols"],
        zip_to_territory=zip_to_terr,
        territory_relativities=terr_rels,
        worked_examples=meta["worked_examples"],
    )


def parse_geico_serff_pdf(
    pdf_path: Path | str,
    *,
    state: str,
    source_type: FilingSourceType = "serff_pdf",
    zip_geo: UsZipGeoIndex | None = None,
) -> CompiledCarrierFiling:
    """Parse GEICO-style Territory Relativity table + Territory-to-ZIP range crosswalk."""
    text, digest = _extract_pdf_text(pdf_path)
    meta = extract_serff_header_meta(text, state=state, default_carrier="GEICO")
    base = parse_coverage_base_rates(text)

    terr_rels: dict[str, TerritoryRelativities] = {}
    for m in re.finditer(r"^TERRITORY\s+([A-Za-z0-9_\-]+)\s+(.+)$", text, re.IGNORECASE | re.MULTILINE):
        tcode = m.group(1).strip()
        rest = m.group(2).strip()
        if "BI=" in rest.upper():
            covs = _parse_kv_coverages(rest, fold_pip_into_bi=False)
            terr_rels[tcode] = TerritoryRelativities(
                territory_code=tcode,
                bi=q_four(covs["bi"]),
                pd=q_four(covs["pd"]),
                coll=q_four(covs["coll"]),
                comp=q_four(covs["comp"]),
                um=q_four(covs["um"]),
            )
        else:
            nums = [Decimal(x) for x in re.findall(r"[0-9]+\.[0-9]+", rest)]
            if len(nums) >= 5:
                terr_rels[tcode] = TerritoryRelativities(
                    territory_code=tcode,
                    bi=q_four(nums[0]),
                    pd=q_four(nums[1]),
                    coll=q_four(nums[2]),
                    comp=q_four(nums[3]),
                    um=q_four(nums[4]),
                )

    zip_to_terr = _parse_crosswalk_lines(text, "TERR_ZIPS", state=meta["state"], zip_geo=zip_geo)
    zip_to_terr = {z: t for z, t in zip_to_terr.items() if t in terr_rels}
    if not terr_rels or not zip_to_terr:
        raise ValueError(f"GEICO SERFF parser extracted 0 territory/ZIP rows from {pdf_path}")

    return CompiledCarrierFiling(
        filing_id=meta["filing_id"],
        state=meta["state"],
        carrier=meta["carrier"],
        serff_tracking_number=meta["serff_tracking_number"],
        effective_date=meta["effective_date"],
        source_type=source_type,
        source_sha256=digest,
        market_share_weight=meta["market_share_weight"],
        base_rates=base,
        vehicle_class_symbols=meta["symbols"],
        zip_to_territory=zip_to_terr,
        territory_relativities=terr_rels,
        worked_examples=meta["worked_examples"],
    )


def parse_state_farm_serff_pdf(
    pdf_path: Path | str,
    *,
    state: str,
    source_type: FilingSourceType = "serff_pdf",
    zip_geo: UsZipGeoIndex | None = None,
) -> CompiledCarrierFiling:
    """Parse State Farm direct dollar-per-territory table + ZIP crosswalk into base x multipliers."""
    text, digest = _extract_pdf_text(pdf_path)
    meta = extract_serff_header_meta(text, state=state, default_carrier="State Farm")

    terr_dollars: dict[str, dict[str, Decimal]] = {}
    for m in re.finditer(r"^TERR_BASE\s+([A-Za-z0-9_\-]+)\s+(.+)$", text, re.IGNORECASE | re.MULTILINE):
        tcode = m.group(1).strip()
        covs = _parse_kv_coverages(m.group(2), fold_pip_into_bi=True)
        if {"bi", "pd", "coll", "comp", "um"}.issubset(covs):
            terr_dollars[tcode] = covs

    zip_to_terr = _parse_crosswalk_lines(text, "TERR_ZIPS", state=meta["state"], zip_geo=zip_geo)
    zip_to_terr = {z: t for z, t in zip_to_terr.items() if t in terr_dollars}
    if not terr_dollars or not zip_to_terr:
        raise ValueError(f"State Farm SERFF parser extracted 0 territory base rows from {pdf_path}")

    # Normalize against statewide median dollar rates per coverage
    med_base = {
        cov: q_cent(Decimal(str(median([float(d[cov]) for d in terr_dollars.values()]))))
        for cov in ("bi", "pd", "coll", "comp", "um")
    }
    base = CoverageBaseRates(**med_base)
    terr_rels = {
        tcode: TerritoryRelativities(
            territory_code=tcode,
            bi=q_four(covs["bi"] / base.bi),
            pd=q_four(covs["pd"] / base.pd),
            coll=q_four(covs["coll"] / base.coll),
            comp=q_four(covs["comp"] / base.comp),
            um=q_four(covs["um"] / base.um),
        )
        for tcode, covs in terr_dollars.items()
    }

    return CompiledCarrierFiling(
        filing_id=meta["filing_id"],
        state=meta["state"],
        carrier=meta["carrier"],
        serff_tracking_number=meta["serff_tracking_number"],
        effective_date=meta["effective_date"],
        source_type=source_type,
        source_sha256=digest,
        market_share_weight=meta["market_share_weight"],
        base_rates=base,
        vehicle_class_symbols=meta["symbols"],
        zip_to_territory=zip_to_terr,
        territory_relativities=terr_rels,
        worked_examples=meta["worked_examples"],
    )


def parse_allstate_travelers_serff_pdf(
    pdf_path: Path | str,
    *,
    state: str,
    source_type: FilingSourceType = "serff_pdf",
    zip_geo: UsZipGeoIndex | None = None,
) -> CompiledCarrierFiling:
    """Parse Allstate/Travelers geographic rating tier/band factor matrix + ZIP assignments."""
    text, digest = _extract_pdf_text(pdf_path)
    meta = extract_serff_header_meta(text, state=state, default_carrier="Allstate")
    base = parse_coverage_base_rates(text)

    terr_rels: dict[str, TerritoryRelativities] = {}
    for m in re.finditer(r"^TIER\s+([A-Za-z0-9_\-]+)\s+(.+)$", text, re.IGNORECASE | re.MULTILINE):
        tid = m.group(1).strip()
        rest = m.group(2).strip()
        m_scalar = re.search(r"FACTOR\s*=\s*([0-9.]+)", rest, re.IGNORECASE)
        if m_scalar:
            f = q_four(Decimal(m_scalar.group(1)))
            terr_rels[tid] = TerritoryRelativities(territory_code=tid, bi=f, pd=f, coll=f, comp=f, um=f)
        else:
            covs = _parse_kv_coverages(rest, fold_pip_into_bi=False)
            terr_rels[tid] = TerritoryRelativities(
                territory_code=tid,
                bi=q_four(covs["bi"]),
                pd=q_four(covs["pd"]),
                coll=q_four(covs["coll"]),
                comp=q_four(covs["comp"]),
                um=q_four(covs["um"]),
            )

    zip_to_terr = _parse_crosswalk_lines(text, "TIER_ZIPS", state=meta["state"], zip_geo=zip_geo)
    zip_to_terr = {z: t for z, t in zip_to_terr.items() if t in terr_rels}
    if not terr_rels or not zip_to_terr:
        raise ValueError(f"Allstate/Travelers SERFF parser extracted 0 tier/ZIP rows from {pdf_path}")

    return CompiledCarrierFiling(
        filing_id=meta["filing_id"],
        state=meta["state"],
        carrier=meta["carrier"],
        serff_tracking_number=meta["serff_tracking_number"],
        effective_date=meta["effective_date"],
        source_type=source_type,
        source_sha256=digest,
        market_share_weight=meta["market_share_weight"],
        base_rates=base,
        vehicle_class_symbols=meta["symbols"],
        zip_to_territory=zip_to_terr,
        territory_relativities=terr_rels,
        worked_examples=meta["worked_examples"],
    )


_FAMILY_DISPATCH = {
    "progressive": parse_progressive_serff_pdf,
    "geico": parse_geico_serff_pdf,
    "state_farm": parse_state_farm_serff_pdf,
    "allstate_travelers": parse_allstate_travelers_serff_pdf,
}


def compile_carrier_serff_pdf(
    pdf_path: Path | str,
    *,
    state: str,
    carrier_family: CarrierFamily = "auto",
    source_type: FilingSourceType = "serff_pdf",
    zip_geo: UsZipGeoIndex | None = None,
) -> CompiledCarrierFiling:
    """Auto-detect or dispatch to the matching multi-state carrier SERFF PDF parser."""
    fam = carrier_family
    if fam == "auto":
        text, _ = _extract_pdf_text(pdf_path)
        fam = detect_carrier_family(text)  # type: ignore[assignment]
    parser = _FAMILY_DISPATCH.get(fam)
    if parser is None:
        raise ValueError(f"Unsupported carrier_family: {carrier_family!r}")
    return parser(pdf_path, state=state, source_type=source_type, zip_geo=zip_geo)


def render_carrier_serff_fixture_pdf(
    family: str,
    state: str,
    spec: dict[str, Any],
    output_pdf: Path | str,
) -> Path:
    """Render a native carrier-layout SERFF PDF fixture using PyMuPDF for offline testing."""
    out = Path(output_pdf)
    out.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = [
        f"FILING_ID: {spec['filing_id']}",
        f"STATE: {state.upper()}",
        f"CARRIER: {spec['carrier']}",
        f"SERFF_TRACKING_NUMBER: {spec['serff_tracking_number']}",
        f"EFFECTIVE_DATE: {spec.get('effective_date', '2026-01-01')}",
        f"MARKET_SHARE_WEIGHT: {spec.get('market_share_weight', '0.25')}",
        "",
    ]

    if family in ("progressive", "geico", "allstate_travelers"):
        b = spec["base_rates"]
        pip_part = f" PIP={b['pip']}" if "pip" in b else ""
        lines.append("=== STATEWIDE COVERAGE BASE RATES ===")
        lines.append(f"BI={b['bi']} PD={b['pd']} COLL={b['coll']} COMP={b['comp']} UM={b['um']}{pip_part}")
        lines.append("")

    for vc, sym in sorted(spec.get("symbols", DEFAULT_VEHICLE_SYMBOLS).items()):
        lines.append(f"SYMBOL {vc}={sym}")
    lines.append("")

    if family == "progressive":
        lines.append("=== ZIP TERRITORY FACTORS ===")
        for zc, mults in spec["zip_factors"].items():
            lines.append(
                f"{zc} {mults['bi']} {mults['pd']} {mults['coll']} {mults['comp']} {mults['um']}"
            )
    elif family == "geico":
        lines.append("=== TERRITORY FACTORS ===")
        for tid, mults in spec["territories"].items():
            lines.append(
                f"TERRITORY {tid} {mults['bi']} {mults['pd']} {mults['coll']} {mults['comp']} {mults['um']}"
            )
        lines.append("=== TERRITORY ZIP CROSSWALK ===")
        for tid, expr in spec["zip_crosswalk"].items():
            lines.append(f"TERR_ZIPS {tid}: {expr}")
    elif family == "state_farm":
        lines.append("=== TERRITORY DOLLAR BASE RATES ===")
        for tid, b in spec["territory_dollars"].items():
            pip_part = f" PIP={b['pip']}" if "pip" in b else ""
            lines.append(
                f"TERR_BASE {tid} BI={b['bi']} PD={b['pd']} COLL={b['coll']} COMP={b['comp']} UM={b['um']}{pip_part}"
            )
        lines.append("=== TERRITORY ZIP CROSSWALK ===")
        for tid, expr in spec["zip_crosswalk"].items():
            lines.append(f"TERR_ZIPS {tid}: {expr}")
    elif family == "allstate_travelers":
        lines.append("=== TIER FACTORS ===")
        for tid, factor in spec["tiers"].items():
            lines.append(f"TIER {tid} FACTOR={factor}")
        lines.append("=== TIER ZIP ASSIGNMENTS ===")
        for tid, expr in spec["zip_crosswalk"].items():
            lines.append(f"TIER_ZIPS {tid}: {expr}")
    else:
        raise ValueError(f"Unsupported fixture family: {family}")

    if spec.get("worked_examples"):
        lines.append("")
        lines.append("=== WORKED EXAMPLES ===")
        for ex in spec["worked_examples"]:
            lines.append(f"WORKED_EXAMPLE {ex['zip_code']} {ex['vehicle_class']} {ex['expected_annual_premium']}")

    doc = pymupdf.open()
    page = doc.new_page()
    y = 48
    for ln in lines:
        if y > 780:
            page = doc.new_page()
            y = 48
        page.insert_text((44, y), ln, fontsize=9)
        y += 13
    doc.save(str(out))
    doc.close()
    return out

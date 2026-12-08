"""pymupdf SERFF rate-manual PDF compiler, rating math, and CA CDI survey CSV parser."""

from __future__ import annotations

import csv
import io
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

import pymupdf

from ..data_loader import sha256_file
from ..models import q_cent
from .models import (
    CarrierZipQuote,
    CompiledCarrierFiling,
    CoverageBaseRates,
    TerritoryRelativities,
    WorkedExample,
)


def rate_zip_for_filing(
    filing: CompiledCarrierFiling, zip_code: str, vehicle_class: str
) -> CarrierZipQuote:
    """Evaluate exact coverage-split rating algorithm for one carrier, ZIP, and vehicle class."""
    zc = zip_code.strip().zfill(5)
    terr_code = filing.zip_to_territory[zc]
    rel = filing.territory_relativities[terr_code]
    sym = filing.vehicle_class_symbols[vehicle_class]
    base = filing.base_rates

    bi = q_cent(base.bi * rel.bi * sym)
    pd = q_cent(base.pd * rel.pd * sym)
    coll = q_cent(base.coll * rel.coll * sym)
    comp = q_cent(base.comp * rel.comp * sym)
    um = q_cent(base.um * rel.um * sym)
    annual = q_cent(bi + pd + coll + comp + um)

    return CarrierZipQuote(
        carrier=filing.carrier,
        serff_tracking_number=filing.serff_tracking_number,
        territory_code=terr_code,
        bi=bi,
        pd=pd,
        coll=coll,
        comp=comp,
        um=um,
        annual_premium=annual,
        market_share_weight=filing.market_share_weight,
    )


def verify_filing_worked_examples(
    filing: CompiledCarrierFiling,
    tolerance: Decimal = Decimal("1.00"),
    require_examples: bool = True,
) -> tuple[bool, list[dict[str, Any]]]:
    """Verify compiled rating tables reproduce every worked example inside the filing within tolerance."""
    if not filing.worked_examples:
        msg = "Filing contains zero worked examples for independent verification"
        return (not require_examples), [{"status": "unverified_no_examples", "passed": None, "message": msg}]
    checks: list[dict[str, Any]] = []
    all_ok = True
    for ex in filing.worked_examples:
        quote = rate_zip_for_filing(filing, ex.zip_code, ex.vehicle_class)
        diff = abs(quote.annual_premium - ex.expected_annual_premium)
        ok = diff <= tolerance
        if not ok:
            all_ok = False
        checks.append(
            {
                "zip_code": ex.zip_code,
                "vehicle_class": ex.vehicle_class,
                "expected": str(ex.expected_annual_premium),
                "computed": str(quote.annual_premium),
                "abs_diff": str(diff),
                "passed": ok,
            }
        )
    return all_ok, checks


def generate_reference_serff_pdf(
    filing: CompiledCarrierFiling, output_pdf: Path | str
) -> Path:
    """Render a multi-page structured SERFF-format rate manual PDF using PyMuPDF."""
    out = Path(output_pdf)
    out.parent.mkdir(parents=True, exist_ok=True)

    lines: list[str] = [
        "=== FILING METADATA ===",
        f"FILING_ID: {filing.filing_id}",
        f"STATE: {filing.state}",
        f"CARRIER: {filing.carrier}",
        f"SERFF_TRACKING_NUMBER: {filing.serff_tracking_number}",
        f"EFFECTIVE_DATE: {filing.effective_date}",
        f"MARKET_SHARE_WEIGHT: {filing.market_share_weight}",
        f"PERSONA: {filing.persona.liability_limits} | COMP={filing.persona.comp_deductible} | COLL={filing.persona.coll_deductible} | BIZ_USE={filing.persona.business_use_endorsement}",
        "",
        "=== COVERAGE BASE RATES ===",
        f"BI={filing.base_rates.bi} PD={filing.base_rates.pd} COLL={filing.base_rates.coll} COMP={filing.base_rates.comp} UM={filing.base_rates.um}",
        "",
        "=== VEHICLE CLASS SYMBOLS ===",
    ]
    for vc, sym in sorted(filing.vehicle_class_symbols.items()):
        lines.append(f"SYMBOL {vc}={sym}")

    lines.append("")
    lines.append("=== TERRITORY RELATIVITIES ===")
    for tcode, rel in sorted(filing.territory_relativities.items()):
        lines.append(
            f"TERRITORY {tcode} BI={rel.bi} PD={rel.pd} COLL={rel.coll} COMP={rel.comp} UM={rel.um}"
        )

    lines.append("")
    lines.append("=== ZIP TO TERRITORY TABLE ===")
    for zc, tcode in sorted(filing.zip_to_territory.items()):
        lines.append(f"ZIP {zc} -> {tcode}")

    lines.append("")
    lines.append("=== WORKED EXAMPLES ===")
    for ex in filing.worked_examples:
        lines.append(
            f"EXAMPLE zip={ex.zip_code} class={ex.vehicle_class} expected={ex.expected_annual_premium} desc={ex.description}"
        )

    # Paginate cleanly across multiple PDF pages (~45 lines per page)
    doc = pymupdf.open()
    lines_per_page = 44
    for start in range(0, len(lines), lines_per_page):
        chunk = lines[start : start + lines_per_page]
        page = doc.new_page(width=612, height=792)
        y = 48
        page.insert_text((48, y), f"SERFF RATE MANUAL - {filing.carrier} ({filing.state})", fontsize=10)
        y += 20
        for line in chunk:
            page.insert_text((48, y), line, fontsize=9)
            y += 14
    doc.save(str(out))
    doc.close()
    return out


def compile_filing_from_pdf(
    pdf_path: Path | str,
    source_type: str = "serff_pdf",
) -> CompiledCarrierFiling:
    """Parse a multi-page SERFF rate-manual PDF via PyMuPDF into a CompiledCarrierFiling."""
    path = Path(pdf_path)
    doc = pymupdf.open(str(path))
    full_text = "\n".join(page.get_text("text") for page in doc)
    doc.close()

    meta: dict[str, str] = {}
    base_rates: CoverageBaseRates | None = None
    symbols: dict[str, Decimal] = {}
    terrs: dict[str, TerritoryRelativities] = {}
    zip_map: dict[str, str] = {}
    examples: list[WorkedExample] = []

    for raw_line in full_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        for key in ("FILING_ID", "STATE", "CARRIER", "SERFF_TRACKING_NUMBER", "EFFECTIVE_DATE", "MARKET_SHARE_WEIGHT"):
            if line.startswith(f"{key}:"):
                meta[key] = line.split(":", 1)[1].strip()

        if line.startswith("BI=") and "PD=" in line:
            kv = dict(re.findall(r"([A-Z]+)=([0-9.]+)", line))
            base_rates = CoverageBaseRates(
                bi=Decimal(kv["BI"]),
                pd=Decimal(kv["PD"]),
                coll=Decimal(kv["COLL"]),
                comp=Decimal(kv["COMP"]),
                um=Decimal(kv["UM"]),
            )
        elif line.startswith("SYMBOL "):
            m = re.match(r"SYMBOL\s+([a-z0-9_]+)=([0-9.]+)", line)
            if m:
                symbols[m.group(1)] = Decimal(m.group(2))
        elif line.startswith("TERRITORY "):
            m = re.match(
                r"TERRITORY\s+(\S+)\s+BI=([0-9.]+)\s+PD=([0-9.]+)\s+COLL=([0-9.]+)\s+COMP=([0-9.]+)\s+UM=([0-9.]+)",
                line,
            )
            if m:
                terrs[m.group(1)] = TerritoryRelativities(
                    territory_code=m.group(1),
                    bi=Decimal(m.group(2)),
                    pd=Decimal(m.group(3)),
                    coll=Decimal(m.group(4)),
                    comp=Decimal(m.group(5)),
                    um=Decimal(m.group(6)),
                )
        elif line.startswith("ZIP "):
            m = re.match(r"ZIP\s+(\d{5})\s*->\s*(\S+)", line)
            if m:
                zip_map[m.group(1)] = m.group(2)
        elif line.startswith("EXAMPLE "):
            m = re.match(
                r"EXAMPLE\s+zip=(\d{5})\s+class=([a-z0-9_]+)\s+expected=([0-9.]+)(?:\s+desc=(.*))?",
                line,
            )
            if m:
                examples.append(
                    WorkedExample(
                        zip_code=m.group(1),
                        vehicle_class=m.group(2),
                        expected_annual_premium=Decimal(m.group(3)),
                        description=(m.group(4) or "").strip(),
                    )
                )

    if base_rates is None or not meta.get("FILING_ID") or not zip_map:
        raise ValueError(f"Failed to extract structured SERFF rate tables from {path}")

    return CompiledCarrierFiling(
        filing_id=meta["FILING_ID"],
        state=meta["STATE"],
        carrier=meta["CARRIER"],
        serff_tracking_number=meta["SERFF_TRACKING_NUMBER"],
        effective_date=meta["EFFECTIVE_DATE"],
        source_type=source_type,  # type: ignore[arg-type]
        source_sha256=sha256_file(path),
        market_share_weight=Decimal(meta["MARKET_SHARE_WEIGHT"]),
        base_rates=base_rates,
        vehicle_class_symbols=symbols,
        zip_to_territory=zip_map,
        territory_relativities=terrs,
        worked_examples=examples,
    )


def parse_cdi_survey_csv(csv_path_or_text: Path | str) -> list[dict[str, str]]:
    """Parse State DOI / CA CDI Automobile Premium Comparison Survey CSV records."""
    if isinstance(csv_path_or_text, Path) or (
        isinstance(csv_path_or_text, str)
        and "\n" not in csv_path_or_text
        and Path(csv_path_or_text).exists()
    ):
        text = Path(csv_path_or_text).read_text(encoding="utf-8")
    else:
        text = str(csv_path_or_text)

    reader = csv.DictReader(io.StringIO(text.strip()))
    rows: list[dict[str, str]] = []
    for row in reader:
        rows.append({k.strip().lower(): (v or "").strip() for k, v in row.items() if k})
    return rows

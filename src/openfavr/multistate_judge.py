"""Outside Judge 17: 50-State OpenRatebook DOI Adapters, PDF Rate Ingestion & Top-50 Metro Coverage."""

from __future__ import annotations

import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pymupdf

from .calculator import calculate_driver_rate
from .data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotStore
from .models import Employee, FavrProgramConfig, Locality, q_cent
from .openratebook.multistate import (
    STATE_DOI_ADAPTERS,
    get_state_doi_adapter,
    ingest_state_doi_csv,
    ingest_state_doi_pdf,
)
from .openratebook.store import OpenRatebookStore
from .web import api_ratebook_states, app


def _write_state_csv(path: Path, header: str, rows: list[str]) -> Path:
    path.write_text("\n".join([header, *rows]) + "\n", encoding="utf-8")
    return path


def _make_doi_pdf(path: Path, title: str, table_lines: list[str]) -> Path:
    doc = pymupdf.open()
    page = doc.new_page()
    y = 60
    page.insert_text((50, y), title, fontsize=13)
    y += 28
    for line in table_lines:
        page.insert_text((50, y), line, fontsize=10)
        y += 18
    doc.save(str(path))
    doc.close()
    return path


def run_multistate_expansion_judge(work_dir: Path | str | None = None) -> dict[str, Any]:
    """Run Outside Judge 17 verifying multi-state DOI CSV/PDF adapters and 50-metro coverage."""
    if work_dir is None:
        with tempfile.TemporaryDirectory(prefix="openfavr_judge17_") as tmp:
            return _run_in_dir(Path(tmp))
    return _run_in_dir(Path(work_dir))


def _run_in_dir(root: Path) -> dict[str, Any]:
    checks: dict[str, dict[str, Any]] = {}

    # Judge 17A: 21 Explicit DOI Adapters + 50-State+DC SERFF Fallback + Web Route
    or_meta = get_state_doi_adapter("OR")
    ut_meta = get_state_doi_adapter("UT")
    invalid_rejected = False
    try:
        get_state_doi_adapter("ZZ")
    except ValueError:
        invalid_rejected = True

    web_states = api_ratebook_states()
    openapi_paths = set(app.openapi().get("paths", {}).keys())
    checks["judge_17a_50state_adapters"] = {
        "passed": (
            len(STATE_DOI_ADAPTERS) == 21
            and or_meta.default_citation == "SERFF-FILING-OR"
            and ut_meta.default_citation == "SERFF-FILING-UT"
            and invalid_rejected
            and len(web_states["explicit_adapters"]) == 21
            and web_states["all_50_states_serff_supported"] is True
            and "/api/ratebook/states" in openapi_paths
        ),
        "explicit_adapter_count": len(STATE_DOI_ADAPTERS),
        "or_citation": or_meta.default_citation,
        "invalid_code_rejected": invalid_rejected,
    }

    # Judge 17B: Multi-State CSV Ingestion (6 New Explicit States + 1 Generic SERFF State) + FAVR Calc
    db_path = root / "multistate.sqlite"
    csv_fixtures = {
        "NJ": ("07102", ["GEICO,07102,Essex,$3100.00,0.50", "NJM,07102,Essex,$2900.00,0.50"]),
        "PA": ("19103", ["Erie Insurance,19103,Philly,$2450.00,0.55", "Progressive,19103,Philly,$2650.00,0.45"]),
        "GA": ("30303", ["State Farm,30303,Fulton,$2850.00,0.60", "Allstate,30303,Fulton,$3050.00,0.40"]),
        "WA": ("98101", ["PEMCO,98101,King,$2300.00,0.40", "Safeco,98101,King,$2500.00,0.60"]),
        "MA": ("02110", ["Arbella,02110,Suffolk,$2400.00,0.50", "Commerce,02110,Suffolk,$2600.00,0.50"]),
        "OR": ("97204", ["Country Financial,97204,Multnomah,$2150.00,0.50", "Mutual of Enumclaw,97204,Multnomah,$2250.00,0.50"]),
    }
    ingested_states: dict[str, int] = {}
    for st, (_zip, rows) in csv_fixtures.items():
        p = _write_state_csv(
            root / f"{st.lower()}.csv",
            "CompanyName,ZipCode,County,AnnualPremium,MarketShareWeight",
            rows,
        )
        res = ingest_state_doi_csv(st, p, db_path)
        ingested_states[st] = int(res["rows_inserted"])

    rstore = OpenRatebookStore(db_path)
    nj_lookup = rstore.lookup_zip("NJ", "07102", "compact_suv")
    or_lookup = rstore.lookup_zip("OR", "97204", "compact_suv")

    store_with_rb = SnapshotStore(DEFAULT_SNAPSHOT_DIR, verify=True, ratebook_db=db_path)
    prog = FavrProgramConfig(
        program_name="Multi-State Test 2026",
        tax_year=2026,
        standard_vehicle_id="toyota_rav4_le_2026",
    )
    nj_emp = Employee(
        employee_id="NJ01",
        name="Newark Rep",
        residence=Locality(city="Newark", state="NJ", zip_code="07102"),
        driving_territory=Locality(city="Newark", state="NJ", zip_code="07102"),
        hire_date=date(2026, 1, 1),
    )
    or_emp = Employee(
        employee_id="OR01",
        name="Portland Rep",
        residence=Locality(city="Portland", state="OR", zip_code="97204"),
        driving_territory=Locality(city="Portland", state="OR", zip_code="97204"),
        hire_date=date(2026, 1, 1),
    )
    nj_rate = calculate_driver_rate(prog, nj_emp, store_with_rb)
    or_rate = calculate_driver_rate(prog, or_emp, store_with_rb)

    checks["judge_17b_multistate_ingestion_and_favr"] = {
        "passed": (
            all(cnt == 12 for cnt in ingested_states.values())
            and nj_lookup is not None
            and nj_lookup.annual_premium == Decimal("3000.00")
            and "NJ-DOBI-GUIDE" in nj_lookup.serff_tracking_numbers
            and or_lookup is not None
            and or_lookup.annual_premium == Decimal("2200.00")
            and "SERFF-FILING-OR" in or_lookup.serff_tracking_numbers
            and nj_rate.breakdown.annual_insurance == Decimal("3000.00")
            and nj_rate.breakdown.insurance_granularity == "serff_zip_filed"
            and or_rate.breakdown.annual_insurance == Decimal("2200.00")
        ),
        "ingested_rows": ingested_states,
        "nj_annual_insurance": str(nj_rate.breakdown.annual_insurance),
        "or_annual_insurance": str(or_rate.breakdown.annual_insurance),
    }

    # Judge 17C: State DOI PDF Rate Table Ingestion (Maryland MIA Simulation)
    md_pdf = _make_doi_pdf(
        root / "md_mia_rates.pdf",
        "Maryland Insurance Administration Auto Comparison Table (2026)",
        [
            "Carrier ZIP Territory AnnualPremium",
            "GEICO 21201 Baltimore $2410.00 MD-MIA-2026",
            "Progressive 21201 Baltimore $2690.00 MD-MIA-2026",
            "Erie Insurance 20850 Montgomery $1850.00",
        ],
    )
    md_res = ingest_state_doi_pdf("MD", md_pdf, db_path)
    md_lookup = rstore.lookup_zip("MD", "21201", "compact_suv")
    expected_md_avg = q_cent((Decimal("2410.00") + Decimal("2690.00")) / Decimal("2"))
    checks["judge_17c_pdf_rate_table_ingestion"] = {
        "passed": (
            md_res["rows_inserted"] == 18
            and md_res["unique_zips"] == 2
            and len(md_res["source_sha256"]) == 64
            and md_lookup is not None
            and md_lookup.annual_premium == expected_md_avg
            and "MD-MIA-2026" in md_lookup.serff_tracking_numbers
        ),
        "rows_inserted": md_res["rows_inserted"],
        "md_21201_compact_suv": str(md_lookup.annual_premium) if md_lookup else None,
    }

    # Judge 17D: Top-50 Metro Coverage + SHA-256 Sealed Manifest Verification
    verified_store = SnapshotStore(DEFAULT_SNAPSHOT_DIR, verify=True)
    metros = verified_store.naic_insurance["metro_territory_relativities"]
    spot_checks: dict[str, str] = {}
    for city, st in (("Newark", "NJ"), ("Detroit", "MI"), ("Baltimore", "MD"), ("Portland", "OR"), ("Salt Lake City", "UT")):
        _prem, gran, _unc, _cits = verified_store.get_insurance_estimate_with_citations(city, st, "compact_suv")
        spot_checks[f"{city}, {st}"] = gran

    checks["judge_17d_top50_metros_and_manifest"] = {
        "passed": len(metros) == 50 and all(g == "state_doi_territory_adjusted" for g in spot_checks.values()),
        "metro_count": len(metros),
        "spot_checks": spot_checks,
    }

    return {
        "all_passed": all(c["passed"] for c in checks.values()),
        "checks": checks,
    }

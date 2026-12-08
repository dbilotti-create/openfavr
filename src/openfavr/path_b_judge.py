"""Outside Judge 19: Path B Carrier-Family SERFF Parsers, State Pipeline & Dec-Page Calibration."""

from __future__ import annotations

import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from .calculator import calculate_driver_rate
from .data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotStore
from .models import Employee, FavrProgramConfig, Locality
from .openratebook.carrier_parsers import (
    compile_carrier_serff_pdf,
    render_carrier_serff_fixture_pdf,
)
from .openratebook.serff_compiler import verify_filing_worked_examples
from .openratebook.state_pipeline import (
    calibrate_openratebook_against_dec_pages,
    compile_state_serff_directory,
    verify_state_sources_md,
    write_state_sources_md,
)
from .openratebook.store import OpenRatebookStore
from .web import api_ratebook_carrier_parsers, app
from .zip_geo import UsZipGeoIndex


def run_path_b_carrier_parsers_judge(work_dir: Path | str | None = None) -> dict[str, Any]:
    """Run Outside Judge 19 verifying Path B1 carrier parsers, TX pipeline, and Path B3 calibration."""
    if work_dir is None:
        with tempfile.TemporaryDirectory(prefix="openfavr_judge19_") as tmp:
            return _run_in_dir(Path(tmp))
    return _run_in_dir(Path(work_dir))


def _render_four_carrier_fixtures(root: Path) -> dict[str, tuple[str, Path]]:
    fixtures: dict[str, tuple[str, Path]] = {}

    # 1. Progressive (TX — ZIP-direct factor rows)
    tx_prog = render_carrier_serff_fixture_pdf(
        "progressive",
        "TX",
        {
            "filing_id": "PRGS-TX-2026",
            "carrier": "Progressive County Mutual",
            "serff_tracking_number": "PRGS-TX-139001",
            "market_share_weight": "0.45",
            "base_rates": {"bi": "720.00", "pd": "460.00", "coll": "820.00", "comp": "340.00", "um": "210.00"},
            "zip_factors": {
                "75201": {"bi": "1.1500", "pd": "1.1000", "coll": "1.1200", "comp": "1.0800", "um": "1.0500"},
                "75202": {"bi": "1.1200", "pd": "1.0800", "coll": "1.1000", "comp": "1.0600", "um": "1.0400"},
                "77002": {"bi": "1.2200", "pd": "1.1800", "coll": "1.1600", "comp": "1.1400", "um": "1.1000"},
                "78701": {"bi": "0.9600", "pd": "0.9500", "coll": "0.9700", "comp": "0.9400", "um": "0.9500"},
            },
            "worked_examples": [
                {"zip_code": "75201", "vehicle_class": "compact_suv", "expected_annual_premium": "2840.10"},
            ],
        },
        root / "tx_progressive.pdf",
    )
    fixtures["progressive"] = ("TX", tx_prog)

    # 2. GEICO (FL — territory relativities + ZIP ranges + no-fault PIP folding)
    fl_geico = render_carrier_serff_fixture_pdf(
        "geico",
        "FL",
        {
            "filing_id": "GEIC-FL-2026",
            "carrier": "GEICO General Insurance",
            "serff_tracking_number": "GEIC-FL-248100",
            "market_share_weight": "0.40",
            "base_rates": {"bi": "680.00", "pip": "240.00", "pd": "440.00", "coll": "790.00", "comp": "330.00", "um": "220.00"},
            "territories": {
                "MIA1": {"bi": "1.3000", "pd": "1.2500", "coll": "1.2200", "comp": "1.2000", "um": "1.1800"},
                "ORL1": {"bi": "1.0500", "pd": "1.0400", "coll": "1.0300", "comp": "1.0200", "um": "1.0000"},
            },
            "zip_crosswalk": {
                "MIA1": "33130-33135",
                "ORL1": "32801-32803",
            },
            "worked_examples": [
                {"zip_code": "33131", "vehicle_class": "compact_suv", "expected_annual_premium": "3365.40"},
            ],
        },
        root / "fl_geico.pdf",
    )
    fixtures["geico"] = ("FL", fl_geico)

    # 3. State Farm (NY — territory dollar base rates normalized + PIP folding)
    ny_sf = render_carrier_serff_fixture_pdf(
        "state_farm",
        "NY",
        {
            "filing_id": "SFMA-NY-2026",
            "carrier": "State Farm Mutual",
            "serff_tracking_number": "SFMA-NY-512900",
            "market_share_weight": "0.35",
            "territory_dollars": {
                "NYC": {"bi": "980.00", "pip": "320.00", "pd": "590.00", "coll": "1050.00", "comp": "440.00", "um": "280.00"},
                "BUF": {"bi": "540.00", "pip": "200.00", "pd": "360.00", "coll": "680.00", "comp": "270.00", "um": "180.00"},
            },
            "zip_crosswalk": {
                "NYC": "10001-10005",
                "BUF": "14201-14203",
            },
            "worked_examples": [
                {"zip_code": "10001", "vehicle_class": "compact_suv", "expected_annual_premium": "3660.00"},
            ],
        },
        root / "ny_statefarm.pdf",
    )
    fixtures["state_farm"] = ("NY", ny_sf)

    # 4. Allstate / Travelers (NJ — rating tier bands)
    nj_alls = render_carrier_serff_fixture_pdf(
        "allstate_travelers",
        "NJ",
        {
            "filing_id": "ALLS-NJ-2026",
            "carrier": "Allstate New Jersey",
            "serff_tracking_number": "ALLS-NJ-889201",
            "market_share_weight": "0.30",
            "base_rates": {"bi": "810.00", "pd": "480.00", "coll": "860.00", "comp": "350.00", "um": "240.00"},
            "tiers": {"T1": "1.1800", "T2": "0.9500"},
            "zip_crosswalk": {
                "T1": "07030, 07102",
                "T2": "08540",
            },
            "worked_examples": [
                {"zip_code": "07030", "vehicle_class": "compact_suv", "expected_annual_premium": "3233.20"},
            ],
        },
        root / "nj_allstate.pdf",
    )
    fixtures["allstate_travelers"] = ("NJ", nj_alls)

    return fixtures


def _run_in_dir(root: Path) -> dict[str, Any]:
    checks: dict[str, dict[str, Any]] = {}
    zip_geo = UsZipGeoIndex.from_snapshot_dir(DEFAULT_SNAPSHOT_DIR)
    assert zip_geo is not None, "Census zip_geo required for Path B judge"

    # ------------------------------------------------------------------
    # Judge 19A: 4 Carrier-Family Parsers, Auto-Detect & Worked Examples
    # ------------------------------------------------------------------
    fixtures = _render_four_carrier_fixtures(root / "fixtures")
    compiled_by_family: dict[str, Any] = {}
    worked_ok_map: dict[str, bool] = {}
    for fam, (st, pdf_p) in fixtures.items():
        filing = compile_carrier_serff_pdf(
            pdf_p,
            state=st,
            carrier_family="auto",
            source_type="synthetic_serff_pdf_fixture",
            zip_geo=zip_geo,
        )
        ok_w, _details = verify_filing_worked_examples(filing, tolerance=Decimal("0.20"))
        worked_ok_map[fam] = ok_w
        compiled_by_family[fam] = filing

    checks["judge_19a_carrier_family_parsers"] = {
        "passed": (
            len(compiled_by_family) == 4
            and all(worked_ok_map.values())
            and "33131" in compiled_by_family["geico"].zip_to_territory
            and "10001" in compiled_by_family["state_farm"].zip_to_territory
            and "07030" in compiled_by_family["allstate_travelers"].zip_to_territory
        ),
        "worked_examples_passed": worked_ok_map,
        "zip_counts": {k: len(v.zip_to_territory) for k, v in compiled_by_family.items()},
    }

    # ------------------------------------------------------------------
    # Judge 19B: Full TX 3-Carrier State Pipeline, Tamper Check, Census ZCTA Neighbors & Benchmark
    # ------------------------------------------------------------------
    tx_raw = root / "raw_tx"
    tx_raw.mkdir(parents=True, exist_ok=True)
    # 1) Progressive TX
    (tx_raw / "01_progressive_tx.pdf").write_bytes(fixtures["progressive"][1].read_bytes())
    # 2) GEICO TX
    render_carrier_serff_fixture_pdf(
        "geico",
        "TX",
        {
            "filing_id": "GEIC-TX-2026",
            "carrier": "GEICO Indemnity",
            "serff_tracking_number": "GEIC-TX-774100",
            "market_share_weight": "0.35",
            "base_rates": {"bi": "700.00", "pd": "450.00", "coll": "800.00", "comp": "320.00", "um": "200.00"},
            "territories": {
                "DAL": {"bi": "1.1400", "pd": "1.1000", "coll": "1.1200", "comp": "1.0800", "um": "1.0600"},
                "HOU": {"bi": "1.2200", "pd": "1.1800", "coll": "1.1700", "comp": "1.1400", "um": "1.1000"},
                "AUS": {"bi": "0.9700", "pd": "0.9600", "coll": "0.9600", "comp": "0.9500", "um": "0.9500"},
            },
            "zip_crosswalk": {"DAL": "75201-75204", "HOU": "77002-77004", "AUS": "78701-78703"},
        },
        tx_raw / "02_geico_tx.pdf",
    )
    # 3) State Farm TX
    render_carrier_serff_fixture_pdf(
        "state_farm",
        "TX",
        {
            "filing_id": "SFMA-TX-2026",
            "carrier": "State Farm Mutual",
            "serff_tracking_number": "SFMA-TX-901220",
            "market_share_weight": "0.20",
            "territory_dollars": {
                "DAL": {"bi": "810.00", "pd": "500.00", "coll": "900.00", "comp": "365.00", "um": "220.00"},
                "HOU": {"bi": "870.00", "pd": "540.00", "coll": "950.00", "comp": "390.00", "um": "235.00"},
                "AUS": {"bi": "690.00", "pd": "430.00", "coll": "780.00", "comp": "315.00", "um": "195.00"},
            },
            "zip_crosswalk": {"DAL": "75201-75204", "HOU": "77002-77004", "AUS": "78701-78703"},
        },
        tx_raw / "03_statefarm_tx.pdf",
    )
    write_state_sources_md(tx_raw)

    # Confirm tamper detection on SOURCES.md
    tampered_copy = root / "tampered_tx"
    tampered_copy.mkdir(parents=True, exist_ok=True)
    for fp in tx_raw.iterdir():
        (tampered_copy / fp.name).write_bytes(fp.read_bytes())
    target_pdf = tampered_copy / "01_progressive_tx.pdf"
    target_pdf.write_bytes(target_pdf.read_bytes() + b"\n%tampered")
    tamper_caught = False
    try:
        verify_state_sources_md(tampered_copy)
    except ValueError:
        tamper_caught = True

    tx_bench_csv = root / "tx_helpinsure_bench.csv"
    tx_bench_csv.write_text(
        "CompanyName,ZipCode,County,AnnualPremium\n"
        "BenchmarkComposite,75201,Dallas,$2800.00\n"
        "BenchmarkComposite,75202,Dallas,$2750.00\n"
        "BenchmarkComposite,77002,Harris,$3000.00\n"
        "BenchmarkComposite,78701,Travis,$2400.00\n",
        encoding="utf-8",
    )
    multi_db = root / "openratebook_multistate.sqlite"
    tx_res = compile_state_serff_directory(
        "TX",
        tx_raw,
        multi_db,
        verify_sources_md=True,
        benchmark_csv=tx_bench_csv,
        source_type="synthetic_serff_pdf_fixture",
    )
    rstore = OpenRatebookStore(multi_db)
    # Dallas PO-Box ZIP 75270 (not directly in PDFs) resolves via TX Census/SCF fallback
    po_box_tx = rstore.lookup_zip("TX", "75270", "compact_suv")

    bench = tx_res["benchmark_crosscheck"] or {}
    checks["judge_19b_tx_state_pipeline"] = {
        "passed": (
            tamper_caught
            and tx_res["filings_compiled"] == 3
            and tx_res["sources_md_verified"] is True
            and tx_res["census_neighbors_indexed"] >= 4
            and tx_res["spatial_continuity"]["passed"] is True
            and float(bench.get("pearson_r", 0)) >= 0.90
            and float(bench.get("median_ape_pct", 99)) <= 5.0
            and po_box_tx is not None
            and po_box_tx.granularity == "serff_zcta_neighbor_fallback"
        ),
        "tamper_caught": tamper_caught,
        "carriers": tx_res["carriers"],
        "pearson_r": bench.get("pearson_r"),
        "median_ape_pct": bench.get("median_ape_pct"),
        "po_box_75270_granularity": po_box_tx.granularity if po_box_tx else None,
    }

    # ------------------------------------------------------------------
    # Judge 19C: Multi-State Tier-1 FAVR Calculations Across TX, FL, NY, NJ
    # ------------------------------------------------------------------
    for fam in ("geico", "state_farm", "allstate_travelers"):
        rstore.upsert_compiled_filing(compiled_by_family[fam])

    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR, verify=True, ratebook_db=multi_db)
    prog = FavrProgramConfig(
        program_name="Path B Multi-State FAVR 2026",
        tax_year=2026,
        standard_vehicle_id="toyota_rav4_le_2026",
    )
    tier1_rates: dict[str, dict[str, Any]] = {}
    for eid, city, st, zc in (
        ("E_TX", "Dallas", "TX", "75201"),
        ("E_FL", "Miami", "FL", "33131"),
        ("E_NY", "New York", "NY", "10001"),
        ("E_NJ", "Hoboken", "NJ", "07030"),
    ):
        emp = Employee(
            employee_id=eid,
            name=eid,
            residence=Locality(city=city, state=st, zip_code=zc),
            driving_territory=Locality(city=city, state=st, zip_code=zc),
            hire_date=date(2026, 1, 1),
        )
        rate = calculate_driver_rate(prog, emp, store)
        tier1_rates[st] = {
            "granularity": rate.breakdown.insurance_granularity,
            "annual_insurance": str(rate.breakdown.annual_insurance),
            "citations": rate.breakdown.insurance_serff_citations,
        }

    checks["judge_19c_multistate_tier1_favr"] = {
        "passed": all(
            v["granularity"] == "serff_zip_filed" and len(v["citations"]) >= 1
            for v in tier1_rates.values()
        ),
        "states": tier1_rates,
    }

    # ------------------------------------------------------------------
    # Judge 19D: Path B3 Dec-Page Drift Calibration & Web Route
    # ------------------------------------------------------------------
    calib = calibrate_openratebook_against_dec_pages(
        [
            {
                "state": "TX",
                "city": "Dallas",
                "zip_code": "75201",
                "vehicle_class": "compact_suv",
                "annualized_policy_premium": tier1_rates["TX"]["annual_insurance"],
            },
            {
                "state": "FL",
                "city": "Miami",
                "zip_code": "33131",
                "vehicle_class": "compact_suv",
                "annualized_policy_premium": "4550.00",  # +35% over 3365.40 -> alerts
            },
        ],
        store,
        drift_threshold_pct=Decimal("0.15"),
    )
    parsers_api = api_ratebook_carrier_parsers()
    openapi_paths = set(app.openapi().get("paths", {}).keys())

    checks["judge_19d_dec_page_calibration_and_api"] = {
        "passed": (
            calib["samples_analyzed"] == 2
            and calib["underpriced_zip_alert_count"] == 1
            and calib["underpriced_zip_alerts"][0]["zip_code"] == "33131"
            and len(parsers_api["carrier_families"]) == 4
            and "/api/ratebook/carrier-parsers" in openapi_paths
        ),
        "calibration": {
            "samples": calib["samples_analyzed"],
            "alerts": calib["underpriced_zip_alert_count"],
            "alert_zip": calib["underpriced_zip_alerts"][0]["zip_code"] if calib["underpriced_zip_alerts"] else None,
        },
    }

    return {
        "all_passed": all(c["passed"] for c in checks.values()),
        "checks": checks,
    }

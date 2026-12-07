"""Three automated outside judges for OpenRatebook (SERFF PDF Exact-Match, DOI Cross-Check, Spatial & Integration)."""

from __future__ import annotations

import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..calculator import calculate_driver_rate
from ..data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotStore
from ..models import Employee, FavrProgramConfig, Locality
from .ca_calibration import (
    CA_PO_BOX_TEST_ZIP,
    build_independent_ca_cdi_reference,
    populate_ca_calibration_store,
)
from .serff_compiler import verify_filing_worked_examples
from .spatial import cross_check_against_doi_survey, validate_spatial_continuity


def run_openratebook_judges(work_dir: Path | str | None = None) -> dict[str, Any]:
    """Run Judges 4, 5, and 6 for OpenRatebook and return a structured scorecard."""
    if work_dir is None:
        with tempfile.TemporaryDirectory(prefix="openratebook_") as tmp:
            return _run_judges_in_dir(Path(tmp))
    return _run_judges_in_dir(Path(work_dir))


def _run_judges_in_dir(root: Path) -> dict[str, Any]:
    db_path = root / "ca_openratebook.sqlite"
    pdf_dir = root / "pdfs"
    qstore, filings = populate_ca_calibration_store(db_path, pdf_dir)

    # Judge 4: Filing Exact-Match Judge (5 PyMuPDF-extracted SERFF PDFs <= $1 on all worked examples)
    example_results: list[dict[str, Any]] = []
    all_examples_ok = True
    total_examples = 0
    for f in filings:
        ok, checks = verify_filing_worked_examples(f, tolerance=Decimal("1.00"))
        total_examples += len(checks)
        if not ok:
            all_examples_ok = False
        example_results.append(
            {
                "carrier": f.carrier,
                "serff_tracking_number": f.serff_tracking_number,
                "source_type": f.source_type,
                "source_sha256": f.source_sha256,
                "passed": ok,
                "checks": checks,
            }
        )
    judge4 = {
        "filings_parsed_from_pdf": len(filings),
        "worked_examples_verified": total_examples,
        "passed": all_examples_ok and len(filings) == 5 and total_examples == 15,
        "filings": example_results,
    }

    # Judge 5: State DOI Cross-Check Judge (50 held-out CA ZIPs: r >= 0.90, MAPE <= 5%)
    cdi_ref = build_independent_ca_cdi_reference(filings, vehicle_class="compact_suv")
    doi_metrics = cross_check_against_doi_survey(qstore, cdi_ref, state="CA", vehicle_class="compact_suv")
    judge5 = {
        **doi_metrics,
        "passed": (
            doi_metrics["matched_zip_count"] >= 50
            and doi_metrics["pearson_r"] >= 0.90
            and doi_metrics["median_ape_pct"] <= 5.0
        ),
    }

    # Judge 6: Spatial Continuity, PO-Box Fallback, OCR-Fault Detection & OpenFAVR Integration
    clean_spatial = validate_spatial_continuity(qstore, "CA", vehicle_class="compact_suv")
    pobox_lookup = qstore.lookup_zip("CA", CA_PO_BOX_TEST_ZIP, "compact_suv")
    pobox_ok = (
        pobox_lookup is not None
        and pobox_lookup.granularity == "serff_zcta_neighbor_fallback"
        and pobox_lookup.uncertainty_pct == Decimal("0.08")
        and len(pobox_lookup.fallback_source_zips) >= 1
    )

    # Integration check with OpenFAVR SnapshotStore + Calculator
    snap = SnapshotStore(DEFAULT_SNAPSHOT_DIR, ratebook_db=db_path)
    prog = FavrProgramConfig(
        program_name="OpenRatebook Integration Check",
        tax_year=2026,
        standard_vehicle_id="toyota_rav4_le_2026",
    )
    sf_emp = Employee(
        employee_id="CA-SF",
        name="SF Driver",
        residence=Locality(city="San Francisco", state="CA", zip_code="94107"),
        driving_territory=Locality(city="San Francisco", state="CA", zip_code="94107"),
        hire_date=date(2026, 1, 1),
    )
    tx_emp = Employee(
        employee_id="TX-DAL",
        name="Dallas Driver",
        residence=Locality(city="Dallas", state="TX", zip_code="75201"),
        driving_territory=Locality(city="Dallas", state="TX", zip_code="75201"),
        hire_date=date(2026, 1, 1),
    )
    sf_rate = calculate_driver_rate(prog, sf_emp, snap)
    tx_rate = calculate_driver_rate(prog, tx_emp, snap)
    integration_ok = (
        sf_rate.breakdown.insurance_granularity == "serff_zip_filed"
        and sf_rate.breakdown.insurance_uncertainty_pct == Decimal("0.04")
        and len(sf_rate.breakdown.insurance_serff_citations) == 5
        and tx_rate.breakdown.insurance_granularity == "state_doi_territory_adjusted"
        and len(tx_rate.breakdown.insurance_serff_citations) == 0
    )

    # Inject a 10x OCR decimal-shift fault on ZIP 94107 and prove Spatial Validator catches it
    qstore.inject_zip_rate_for_test("CA", "94107", "compact_suv", Decimal("10.0"))
    fault_spatial = validate_spatial_continuity(qstore, "CA", vehicle_class="compact_suv")
    ocr_fault_caught = (
        not fault_spatial.passed
        and fault_spatial.anomaly_count >= 1
        and any(a.zip_code == "94107" for a in fault_spatial.anomalies)
    )

    judge6 = {
        "clean_zips_checked": clean_spatial.total_zips_checked,
        "clean_anomalies": clean_spatial.anomaly_count,
        "pobox_fallback_ok": pobox_ok,
        "openfavr_integration_ok": integration_ok,
        "ocr_fault_caught": ocr_fault_caught,
        "passed": clean_spatial.passed and pobox_ok and integration_ok and ocr_fault_caught,
    }

    return {
        "judge_4_filing_exact_match": judge4,
        "judge_5_state_doi_cross_check": judge5,
        "judge_6_spatial_and_integration": judge6,
        "all_passed": judge4["passed"] and judge5["passed"] and judge6["passed"],
    }


def run_real_ca_serff_judge(
    raw_ca_dir: Path | str | None = None,
    work_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Judge 7 (Real Data): Verify real CA SERFF PDFs, 2026 CDI LOOCV accuracy, spatial continuity, and fleet impact."""
    from .ca_serff_parsers import build_real_ca_openratebook_db
    from .store import OpenRatebookStore

    ca_dir = Path(raw_ca_dir) if raw_ca_dir else Path(__file__).resolve().parents[3] / "data" / "raw_filings" / "CA"
    if work_dir is None:
        with tempfile.TemporaryDirectory(prefix="openratebook_real_ca_") as tmp:
            return _run_real_ca_judge_in_dir(ca_dir, Path(tmp))
    return _run_real_ca_judge_in_dir(ca_dir, Path(work_dir))


def _run_real_ca_judge_in_dir(ca_dir: Path, work_dir: Path) -> dict[str, Any]:
    from .ca_serff_parsers import build_real_ca_openratebook_db
    from .store import OpenRatebookStore

    db_path = work_dir / "real_ca.sqlite"
    build_info = build_real_ca_openratebook_db(ca_dir, db_path)
    qstore = OpenRatebookStore(db_path)

    cal = build_info["calibration_and_loocv"]
    c_aaa = cal["carriers"]["IACA-134127792"]
    c_calc = cal["carriers"]["CALC-134469132"]
    c_prgs = cal["carriers"]["PRGS-133915706"]
    comp = cal["composite_vs_cdi_48carrier_median"]

    extraction_ok = (
        c_aaa["zip_count"] >= 1850
        and c_calc["zip_count"] >= 1800
        and c_prgs["zip_count"] >= 1900
        and build_info["unique_ca_zips"] >= 2000
    )
    loocv_ok = (
        c_prgs["pearson_r"] >= 0.95
        and c_prgs["loocv_median_ape_pct"] <= 2.5
        and c_calc["pearson_r"] >= 0.88
        and c_calc["loocv_median_ape_pct"] <= 5.0
        and c_aaa["pearson_r"] >= 0.82
        and c_aaa["loocv_median_ape_pct"] <= 3.0
        and comp["loocv_median_ape_pct"] <= 5.0
    )

    spatial = validate_spatial_continuity(qstore, "CA", vehicle_class="compact_suv")

    # Measure real-world fleet shift on Demo SF (94107) and LA (90012) drivers
    prog = FavrProgramConfig(
        program_name="Real CA Shift Check",
        tax_year=2026,
        standard_vehicle_id="toyota_rav4_le_2026",
    )
    sf_emp = Employee(
        employee_id="EMP001",
        name="Elena Rostova",
        residence=Locality(city="San Francisco", state="CA", zip_code="94107"),
        driving_territory=Locality(city="San Francisco", state="CA", zip_code="94107"),
        hire_date=date(2024, 3, 1),
    )
    la_emp = Employee(
        employee_id="EMP002",
        name="Marcus Vance",
        residence=Locality(city="Los Angeles", state="CA", zip_code="90012"),
        driving_territory=Locality(city="Los Angeles", state="CA", zip_code="90012"),
        hire_date=date(2023, 6, 15),
    )
    snap_old = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    snap_real = SnapshotStore(DEFAULT_SNAPSHOT_DIR, ratebook_db=db_path)

    sf_old = calculate_driver_rate(prog, sf_emp, snap_old)
    sf_real = calculate_driver_rate(prog, sf_emp, snap_real)
    la_old = calculate_driver_rate(prog, la_emp, snap_old)
    la_real = calculate_driver_rate(prog, la_emp, snap_real)

    integration_ok = (
        sf_real.breakdown.insurance_granularity == "serff_zip_filed"
        and la_real.breakdown.insurance_granularity == "serff_zip_filed"
        and set(sf_real.breakdown.insurance_serff_citations) == {"CALC-134469132", "IACA-134127792", "PRGS-133915706"}
    )

    return {
        "unique_ca_zips": build_info["unique_ca_zips"],
        "total_zip_class_rows": build_info["total_zip_class_rows"],
        "checksums_verified_count": len(build_info["checksums_verified"]),
        "extraction_ok": extraction_ok,
        "calibration_and_loocv": cal,
        "loocv_ok": loocv_ok,
        "spatial_continuity": {
            "total_zips_checked": spatial.total_zips_checked,
            "anomaly_count": spatial.anomaly_count,
            "passed": spatial.passed,
        },
        "demo_fleet_ca_shift": {
            "sf_94107_old_naic_insurance": str(sf_old.breakdown.annual_insurance),
            "sf_94107_real_serff_insurance": str(sf_real.breakdown.annual_insurance),
            "sf_94107_monthly_fixed_delta": str(sf_real.breakdown.monthly_fixed_payment - sf_old.breakdown.monthly_fixed_payment),
            "la_90012_old_naic_insurance": str(la_old.breakdown.annual_insurance),
            "la_90012_real_serff_insurance": str(la_real.breakdown.annual_insurance),
            "la_90012_monthly_fixed_delta": str(la_real.breakdown.monthly_fixed_payment - la_old.breakdown.monthly_fixed_payment),
        },
        "integration_ok": integration_ok,
        "all_passed": extraction_ok and loocv_ok and spatial.passed and integration_ok,
    }

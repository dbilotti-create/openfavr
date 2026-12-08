"""Wave 3 Release-Readiness Tests: Rate Data, X-Ray Parity, Refresh & OpenRatebook Integrity."""

from __future__ import annotations

import copy
import csv
import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from openfavr.calculator import calculate_driver_rate
from openfavr.data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotIntegrityError, SnapshotStore
from openfavr.dec_page_parser import compute_vin_with_check_digit, generate_sample_dec_page_pdf
from openfavr.excel_workbook import build_cfo_xray_workbook_bytes
from openfavr.models import (
    Employee,
    FavrProgramConfig,
    Locality,
    q_cent,
)
from openfavr.openratebook.ca_serff_parsers import calibrate_filings_to_cdi_2026
from openfavr.openratebook.carrier_parsers import (
    extract_serff_header_meta,
    render_carrier_serff_fixture_pdf,
)
from openfavr.openratebook.models import (
    CompiledCarrierFiling,
    CoverageBaseRates,
    TerritoryRelativities,
)
from openfavr.openratebook.serff_compiler import verify_filing_worked_examples
from openfavr.openratebook.state_pipeline import compile_state_serff_directory, write_state_sources_md
from openfavr.openratebook.store import OpenRatebookStore
from openfavr.paths import resolve_demo_dir, resolve_snapshot_dir
from openfavr.portal import FavrPortalService
from openfavr.refresh import build_quarterly_snapshot
from openfavr.web import XrayAnalyzeRequest, api_xray_analyze
from openfavr.xray import run_shadow_xray

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_12_and_20_rav4_epa_mpg_and_full_10file_manifest(tmp_path: Path) -> None:
    """#12 & #20: Default 2026-q4-r2 snapshot pins RAV4 LE 42/43 MPG, preserves 2026-q4, and hashes all 10 files."""
    r2_dir = resolve_snapshot_dir()
    assert r2_dir.name == "2026-q4-r2"
    s_r2 = SnapshotStore(r2_dir, verify=True)
    assert len(s_r2.manifest["files"]) == 10
    rav_awd = s_r2.get_vehicle("toyota_rav4_le_2026")
    rav_fwd = s_r2.get_vehicle("toyota_rav4_le_fwd_2026")
    assert rav_awd.drivetrain == "AWD" and rav_awd.epa_combined_mpg == Decimal("42.0")
    assert rav_fwd.drivetrain == "FWD" and rav_fwd.epa_combined_mpg == Decimal("43.0")

    # Historical 2026-q4 preserved
    s_hist = SnapshotStore(REPO_ROOT / "data" / "snapshots" / "2026-q4", verify=True)
    assert s_hist.snapshot_id == "2026-q4"

    # Removing one geographic file from manifest fails verification (#20)
    bad_dir = tmp_path / "incomplete_snap"
    build_quarterly_snapshot(r2_dir, bad_dir, snapshot_id="2026-bad")
    mf = json.loads((bad_dir / "manifest.json").read_text(encoding="utf-8"))
    assert len(mf["files"]) == 10
    mf["files"].pop("county_sales_tax_overrides.json")
    (bad_dir / "manifest.json").write_bytes((json.dumps(mf, indent=2) + "\n").encode("utf-8"))
    with pytest.raises(SnapshotIntegrityError, match="county_sales_tax_overrides.json"):
        SnapshotStore(bad_dir, verify=True)


def test_16_idempotent_bls_maintenance_refresh(tmp_path: Path) -> None:
    """#16: Replaying identical BLS maintenance CPI observations never compounds rates."""
    bls_obs = {
        "CUUR0000SETD": [
            {"year": 2026, "period": "M01", "value": "100.0"},
            {"year": 2026, "period": "M06", "value": "110.0"},
        ]
    }
    snap1 = tmp_path / "s1"
    snap2 = tmp_path / "s2"
    build_quarterly_snapshot(DEFAULT_SNAPSHOT_DIR, snap1, snapshot_id="2027-q1", bls_override=bls_obs)
    build_quarterly_snapshot(snap1, snap2, snapshot_id="2027-q2", bls_override=bls_obs)

    r1 = Decimal(json.loads((snap1 / "bls_maintenance.json").read_text(encoding="utf-8"))["base_per_mile_by_class"]["compact_suv"])
    r2 = Decimal(json.loads((snap2 / "bls_maintenance.json").read_text(encoding="utf-8"))["base_per_mile_by_class"]["compact_suv"])
    assert r1 == r2


def test_13_14_15_xray_proration_taxability_and_bls_parity(tmp_path: Path) -> None:
    """#13, #14, #15: X-Ray prorates incumbent rates identically, taxes disqualified fleets, and matches portal CPI."""
    store_cpi = SnapshotStore(resolve_snapshot_dir(), apply_bls_insurance_cpi=True)

    # #13 Dec 1 hire gets 1 month (~31/365) on BOTH sides, not $8,400 full-year incumbent
    dec1_csv = (
        "employee_id,name,city,state,zip_code,hire_date,projected_annual_business_miles,current_monthly_allowance\n"
        "X1,Dec Hire,San Francisco,CA,94107,2026-12-01,6000,700.00\n"
    )
    rep1 = run_shadow_xray(dec1_csv, "flat_allowance", store_cpi, allow_file_path=False)
    assert Decimal(rep1["summary"]["current_reimbursement_paid"]) < Decimal("750.00")

    # #14 1-driver disqualified plan adds employer FICA and marks taxable status in report & workbook
    assert rep1["summary"]["compliance_tax_status"] == "plan_disqualified_taxable_reclass"
    assert Decimal(rep1["summary"]["openfavr_employer_fica"]) > Decimal("0.00")
    assert Decimal(rep1["summary"]["openfavr_total_employer_cost"]) > Decimal(rep1["summary"]["openfavr_annual_payout"])
    xlsx_bytes = build_cfo_xray_workbook_bytes(rep1)
    assert len(xlsx_bytes) > 1000

    # #15 X-Ray quote vs Portal close insurance amount parity on identical first demo driver (no ratebook)
    demo_dir = resolve_demo_dir()
    first_row = list(csv.DictReader((demo_dir / "roster.csv").open("r", encoding="utf-8")))[0]
    xray_csv = (
        "employee_id,name,city,state,zip_code,hire_date,projected_annual_business_miles,current_monthly_allowance\n"
        f"{first_row['employee_id']},{first_row['name']},{first_row['residence_city']},{first_row['residence_state']},"
        f"{first_row['residence_zip']},{first_row['hire_date']},{first_row['projected_annual_business_miles']},600.00\n"
    )
    x_res = api_xray_analyze(XrayAnalyzeRequest(mode="flat_allowance", csv_text=xray_csv, ratebook_db=None))
    assert x_res["snapshot"]["bls_cpi_applied"] is True
    xray_monthly_fixed = Decimal(x_res["driver_rows"][0]["openfavr_monthly_fixed"])

    svc = FavrPortalService(tmp_path / "parity15.sqlite")
    portal_store = svc._store()
    assert portal_store.apply_bls_insurance_cpi is True
    emp0 = Employee(
        employee_id=first_row["employee_id"],
        name=first_row["name"],
        residence=Locality(city=first_row["residence_city"], state=first_row["residence_state"], zip_code=first_row["residence_zip"]),
        driving_territory=Locality(city=first_row["territory_city"], state=first_row["territory_state"], zip_code=first_row["territory_zip"]),
        hire_date=date.fromisoformat(first_row["hire_date"]),
        projected_annual_business_miles=int(first_row["projected_annual_business_miles"]),
        projected_total_annual_miles=int(first_row["projected_total_annual_miles"]),
    )
    portal_rate = calculate_driver_rate(
        FavrProgramConfig(program_name="Parity", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026"),
        emp0,
        portal_store,
    )
    assert portal_rate.breakdown.monthly_fixed_payment == xray_monthly_fixed


def _make_simple_filing(filing_id: str, state: str, carrier: str, eff_date: str, base_usd: str, zips: list[str]) -> CompiledCarrierFiling:
    base = q_cent(Decimal(base_usd) / Decimal("5"))
    return CompiledCarrierFiling(
        filing_id=filing_id,
        state=state,
        carrier=carrier,
        serff_tracking_number=f"SERFF-{filing_id}",
        effective_date=eff_date,
        source_type="serff_pdf",
        source_sha256="0" * 64,
        market_share_weight=Decimal("0.50"),
        base_rates=CoverageBaseRates(bi=base, pd=base, coll=base, comp=base, um=base),
        vehicle_class_symbols={"compact_suv": Decimal("1.00"), "medium_sedan": Decimal("1.00")},
        zip_to_territory={z: "T1" for z in zips},
        territory_relativities={
            "T1": TerritoryRelativities(
                territory_code="T1",
                bi=Decimal("1.00"),
                pd=Decimal("1.00"),
                coll=Decimal("1.00"),
                comp=Decimal("1.00"),
                um=Decimal("1.00"),
            )
        },
        worked_examples=[],
    )


def test_17_provenance_and_carrier_supersession(tmp_path: Path) -> None:
    """#17: Survey-only ZIP reports doi_survey_zip; carrier midyear supersession respects as_of_date."""
    qstore = OpenRatebookStore(tmp_path / "prov.sqlite")
    qstore.upsert_cdi_survey_rows(
        [{"carrier": "SurveyIns", "zip_code": "94107", "vehicle_class": "compact_suv", "annual_premium": "2200.00"}],
        state="CA",
    )
    surv = qstore.lookup_zip("CA", "94107", "compact_suv")
    assert surv is not None
    assert surv.granularity == "doi_survey_zip"
    assert surv.uncertainty_pct == Decimal("0.08")

    # Midyear supersession in TX
    f_jan = _make_simple_filing("TX-C1-JAN", "TX", "Carrier One", "2026-01-01", "2000.00", ["75201"])
    f_jul = _make_simple_filing("TX-C1-JUL", "TX", "Carrier One", "2026-07-01", "2400.00", ["75201"])
    qstore.upsert_compiled_filing(f_jan)
    qstore.upsert_compiled_filing(f_jul)

    res_mar = qstore.lookup_zip("TX", "75201", "compact_suv", as_of_date="2026-03-15")
    res_aug = qstore.lookup_zip("TX", "75201", "compact_suv", as_of_date="2026-08-15")
    assert res_mar is not None and res_mar.annual_premium == Decimal("2000.00") and res_mar.carrier_count == 1
    assert res_aug is not None and res_aug.annual_premium == Decimal("2400.00") and res_aug.carrier_count == 1


def test_18_atomic_staged_publishing_and_multistate_isolation(tmp_path: Path) -> None:
    """#18: Failed build leaves prior DB untouched; publishing CA preserves existing TX data."""
    shared_db = tmp_path / "shared.sqlite"
    qstore = OpenRatebookStore(shared_db)
    f_tx = _make_simple_filing("TX-KEEP", "TX", "Texas Mutual", "2026-01-01", "2100.00", ["75201"])
    qstore.upsert_compiled_filing(f_tx)

    # Attempt CA compile with 1 valid PDF + 1 corrupt PDF -> must abort and leave TX & empty CA untouched
    ca_dir = tmp_path / "bad_ca"
    render_carrier_serff_fixture_pdf(
        "progressive",
        "CA",
        {
            "filing_id": "PRGS-CA-1",
            "carrier": "Progressive West",
            "serff_tracking_number": "PRGS-CA-100",
            "base_rates": {"bi": "400", "pd": "400", "coll": "400", "comp": "400", "um": "400"},
            "zip_factors": {"94107": {"bi": "1.0", "pd": "1.0", "coll": "1.0", "comp": "1.0", "um": "1.0"}},
            "worked_examples": [{"zip_code": "94107", "vehicle_class": "compact_suv", "expected_annual_premium": "2040.00"}],
        },
        ca_dir / "01_good.pdf",
    )
    (ca_dir / "02_corrupt.pdf").write_bytes(b"NOT_A_PDF")
    write_state_sources_md(ca_dir, ["01_good.pdf", "02_corrupt.pdf"])

    with pytest.raises(Exception):
        compile_state_serff_directory("CA", ca_dir, shared_db, carrier_family="progressive")

    assert qstore.lookup_zip("TX", "75201", "compact_suv").annual_premium == Decimal("2100.00")
    assert qstore.list_filings("CA") == []

    # Replacing CA atomically retains TX rows
    f_ca = _make_simple_filing("CA-NEW", "CA", "CA Auto", "2026-01-01", "3000.00", ["94107"])
    qstore.replace_state_data("CA", [f_ca], {})
    assert qstore.lookup_zip("TX", "75201", "compact_suv").annual_premium == Decimal("2100.00")
    assert qstore.lookup_zip("CA", "94107", "compact_suv").annual_premium == Decimal("3000.00")


def test_19_honest_worked_examples_and_unknown_metadata() -> None:
    """#19: Zero worked examples is unverified (not True/[]); missing PDF metadata is flagged as inferred."""
    f_empty = _make_simple_filing("CA-NO-EX", "CA", "No Examples Co", "2026-01-01", "2500.00", ["94107"])
    ok, checks = verify_filing_worked_examples(f_empty)
    assert ok is False
    assert checks[0]["status"] == "unverified_no_examples"

    meta = extract_serff_header_meta("CARRIER: Acme Auto\n", state="CA", default_carrier="Default Co")
    assert meta["serff_tracking_number"] == "UNKNOWN"
    assert meta["effective_date"] == ""
    assert {"serff_tracking_number", "effective_date", "market_share_weight"} <= set(meta["metadata_inferred"])


def test_38_leakage_free_nested_loocv(tmp_path: Path) -> None:
    """#38: Changing a held-out ZIP target leaves its nested LOOCV fold prediction completely unchanged."""
    zips = [f"900{i:02d}" for i in range(10, 20)]
    f1 = _make_simple_filing("F1", "CA", "Carrier A", "2026-01-01", "2000.00", zips)
    f2 = _make_simple_filing("F2", "CA", "Carrier B", "2026-01-01", "2500.00", zips)

    def _run_cal(bump_first_zip: bool) -> dict[str, float]:
        csv_p = tmp_path / f"cdi_{bump_first_zip}.csv"
        with csv_p.open("w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["zip_code", "carrier", "annual_premium"])
            for idx, zc in enumerate(zips):
                mult = 2.0 if (bump_first_zip and idx == 0) else 1.0
                w.writerow([zc, "Carrier A", f"{(2200 + idx * 40) * mult:.2f}"])
                w.writerow([zc, "Carrier B", f"{(2600 + idx * 50) * mult:.2f}"])
        out = calibrate_filings_to_cdi_2026([copy.deepcopy(f1), copy.deepcopy(f2)], csv_p)
        return out["composite_vs_cdi_48carrier_median"]["nested_loocv_predictions"]

    p_base = _run_cal(False)
    p_perturbed = _run_cal(True)
    assert p_base[zips[0]] == p_perturbed[zips[0]]

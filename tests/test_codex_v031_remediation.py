"""Comprehensive regression suite covering all 18 findings from the independent v0.2.0 Codex release review."""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pymupdf
import pytest
from click.testing import CliRunner
from fastapi import HTTPException
from fastapi.testclient import TestClient

from openfavr.backup import create_verified_backup, restore_verified_backup
from openfavr.calculator import calculate_driver_rate
from openfavr.cli import main as cli_main
from openfavr.compliance import EmployeeMileageSummary, evaluate_program_compliance
from openfavr.crypto import PiiVault
from openfavr.data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotStore
from openfavr.dec_page_parser import compute_vin_with_check_digit
from openfavr.exporters import export_adp_csv, export_gusto_csv, export_rippling_csv
from openfavr.io_helpers import load_roster_csv_text
from openfavr.ledger import FavrLedger
from openfavr.mileage_validator import audit_mileage_logs, parse_mileage_csv
from openfavr.models import (
    Employee,
    FavrProgramConfig,
    Locality,
    MileageTrip,
    StandardAutomobile,
    VehicleDeclaration,
    q_cent,
)
from openfavr.paths import resolve_demo_dir
from openfavr.pdf_renderer import render_cpa_signoff_binder_pdf, render_section_607_pdf
from openfavr.portal import FavrPortalService
from openfavr.storage import DownloadSigner
from openfavr.web import (
    ClosePreviewRequest,
    PortalCloseMonthRequest,
    api_portal_admin_close_month,
    api_portal_admin_close_preview,
    app,
)
from openfavr.worker import run_worker_cycle
from openfavr.xray import run_shadow_xray

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_dec_pdf(
    path: Path,
    vin: str,
    eff_date: str = "2026-01-01",
    exp_date: str = "2026-12-31",
    limits: str = "100/300/50",
) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text(
        (50, 60),
        "\n".join(
            [
                "Carrier: Progressive",
                "Policy Number: POL-2026-V031",
                "Named Insured: Fleet Driver",
                f"VIN: {vin}",
                f"Effective Date: {eff_date}",
                f"Expiration Date: {exp_date}",
                f"Liability Limits: {limits}",
                "Comprehensive Deductible: $500",
                "Collision Deductible: $500",
            ]
        ),
    )
    raw = doc.tobytes()
    doc.close()
    path.write_bytes(raw)
    return raw


def _admin_bearer(svc: FavrPortalService, email: str = "adm@test.com") -> str:
    ml = svc.auth.issue_magic_link(email)
    tok, _ = svc.auth.exchange_magic_link(ml)
    return f"Bearer {tok}"


def _clean_employees_and_decls(
    count: int,
    *,
    program_id: str = "MAIN",
    city: str = "Dallas",
    state: str = "TX",
    zip_code: str = "75201",
    hire_date: date = date(2025, 1, 1),
    veh_cost: Decimal = Decimal("31500.00"),
) -> tuple[list[Employee], list[VehicleDeclaration]]:
    emps: list[Employee] = []
    decls: list[VehicleDeclaration] = []
    for i in range(1, count + 1):
        eid = f"{program_id}_E{i}"
        emps.append(
            Employee(
                employee_id=eid,
                name=f"Driver {eid}",
                residence=Locality(city=city, state=state, zip_code=zip_code),
                driving_territory=Locality(city=city, state=state, zip_code=zip_code),
                hire_date=hire_date,
                program_id=program_id,
            )
        )
        decls.append(
            VehicleDeclaration(
                employee_id=eid,
                declaration_type="annual" if hire_date < date(2026, 1, 1) else "initial",
                submitted_date=date(2026, 1, 5),
                coverage_start_date=date(2026, 1, 1),
                make="Toyota",
                model="RAV4",
                model_year=2025,
                vin=compute_vin_with_check_digit(f"2T3P1RFV0PW{i:06d}"),
                purchase_or_cap_cost=veh_cost,
                cost_as_new=veh_cost,
                first_allowance_year=2026,
                first_year_standard_auto_cost=veh_cost,
                insurance_limits_verified=True,
                policy_expiration_date=date(2026, 12, 31),
                odometer_reading=12000,
                no_prohibited_depreciation_attested=True,
            )
        )
    return emps, decls


def test_finding_1_partial_close_via_program_ids_and_ledger_blocked(tmp_path: Path) -> None:
    """#1: Both API shapes (program_id and program_ids) and FavrLedger reject partial or duplicate profiles."""
    db_file = str(tmp_path / "f1_partial.sqlite")
    svc = FavrPortalService(db_file)
    svc.auth.create_user("ADM", "adm@test.com", "admin")
    tok = _admin_bearer(svc)
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    prog_w = FavrProgramConfig(program_name="WEST Fleet", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    prog_e = FavrProgramConfig(program_name="EAST Fleet", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    ew, dw = _clean_employees_and_decls(3, program_id="WEST")
    ee, de = _clean_employees_and_decls(2, program_id="EAST")
    svc.setup_program_and_roster(tok, "WEST", prog_w, ew)
    svc.setup_program_and_roster(tok, "EAST", prog_e, ee)
    for d in dw + de:
        svc.ledger.record_declaration(f"D-{d.employee_id}", d)

    with pytest.raises(HTTPException) as exc1:
        api_portal_admin_close_month(
            PortalCloseMonthRequest(program_id="WEST", period_ym="2026-01", db_path=db_file),
            authorization=tok,
        )
    assert exc1.value.status_code == 400

    with pytest.raises(HTTPException) as exc2:
        api_portal_admin_close_month(
            PortalCloseMonthRequest(
                program_id="ALL",
                program_ids=["WEST"],
                period_ym="2026-01",
                db_path=db_file,
            ),
            authorization=tok,
        )
    assert exc2.value.status_code == 400

    with pytest.raises(ValueError, match="Duplicate program_id"):
        svc.ledger.close_month_multi_profile(["WEST", "WEST"], "2026-01", store)

    with pytest.raises(ValueError, match="Partial close rejected"):
        svc.ledger.close_month_multi_profile(["WEST"], "2026-01", store)

    ok_res = api_portal_admin_close_month(
        PortalCloseMonthRequest(
            program_id="ALL",
            program_ids=["WEST", "EAST"],
            period_ym="2026-01",
            export_dir=str(tmp_path / "exp"),
            db_path=db_file,
        ),
        authorization=tok,
    )
    assert ok_res["close"]["total_employees"] == 5
    assert ok_res["close"]["plan_compliant"] is True


def test_finding_2_calendar_year_eligibility_carry_forward_and_reconciliation(tmp_path: Path) -> None:
    """#2: 1-day gap in Month 1 keeps Feb-Dec disqualified; late-year gap reclaims prior Q1-Q3 provisional tax-free."""
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    prog = FavrProgramConfig(
        program_name="Gap Carry",
        tax_year=2026,
        standard_vehicle_id="toyota_rav4_le_2026",
        projected_annual_business_miles=6250,
        projected_total_annual_miles=12500,
    )

    # Part A: 4 drivers start Jan 1, 5th starts Jan 2 -> 1-day floor gap in Jan -> full year disqualified
    ledger_a = FavrLedger(tmp_path / "gap_jan.sqlite")
    ledger_a.upsert_program("MAIN", prog)
    emps_a, decls_a = _clean_employees_and_decls(5)
    emps_a[4].hire_date = date(2026, 1, 2)
    decls_a[4] = decls_a[4].model_copy(
        update={"declaration_type": "initial", "coverage_start_date": date(2026, 1, 2)}
    )
    for e, d in zip(emps_a, decls_a):
        ledger_a.upsert_employee(e)
        ledger_a.record_declaration(f"D-{e.employee_id}", d)

    trips_a: list[MileageTrip] = []
    for m in range(1, 13):
        for e in emps_a:
            trips_a.append(
                MileageTrip(
                    trip_id=f"GA-{e.employee_id}-{m:02d}",
                    employee_id=e.employee_id,
                    trip_date=date(2026, m, 15),
                    submitted_date=date(2026, m, 16),
                    origin="HQ",
                    destination="Site",
                    business_purpose="Client support visit",
                    miles=Decimal("450.00"),
                )
            )
    ledger_a.record_trips(trips_a)

    for m in range(1, 13):
        c = ledger_a.close_month("MAIN", f"2026-{m:02d}", store)
        assert c["plan_compliant"] is False

    w2_a = {w["employee_id"]: w for w in ledger_a.annual_w2_summary(2026)}
    # 5,400 miles: 2,700 * 0.725 + 2,700 * 0.760 = 4,009.50 exact IRS standard-mileage cap
    e1_w2 = w2_a["MAIN_E1"]
    assert Decimal(e1_w2["annual_nontaxable_reimbursement"]) <= Decimal("4009.50")
    assert q_cent(
        Decimal(e1_w2["annual_nontaxable_reimbursement"]) + Decimal(e1_w2["w2_box_1_3_5_taxable"])
    ) == Decimal(e1_w2["annual_total_paid"])

    # Part B: Compliant Jan-Sep, 1-day gap in October (Q4) reclaims Q1-Q3 provisional tax-free & flags 941-X
    ledger_b = FavrLedger(tmp_path / "gap_oct.sqlite")
    ledger_b.upsert_program("MAIN", prog)
    emps_b, decls_b = _clean_employees_and_decls(5)
    emps_b[4].termination_date = date(2026, 10, 14)
    emps_b.append(
        Employee(
            employee_id="MAIN_E6",
            name="Replacer E6",
            residence=Locality(city="Dallas", state="TX", zip_code="75201"),
            driving_territory=Locality(city="Dallas", state="TX", zip_code="75201"),
            hire_date=date(2026, 10, 16),  # Oct 15 has only 4 qualifying drivers!
            program_id="MAIN",
        )
    )
    decls_b.append(
        VehicleDeclaration(
            employee_id="MAIN_E6",
            declaration_type="initial",
            submitted_date=date(2026, 10, 18),
            coverage_start_date=date(2026, 10, 16),
            make="Toyota",
            model="RAV4",
            model_year=2026,
            vin=compute_vin_with_check_digit("2T3P1RFV0PW999999"),
            purchase_or_cap_cost=Decimal("31500.00"),
            cost_as_new=Decimal("31500.00"),
            first_allowance_year=2026,
            first_year_standard_auto_cost=Decimal("31500.00"),
            insurance_limits_verified=True,
            policy_expiration_date=date(2026, 12, 31),
            odometer_reading=500,
            no_prohibited_depreciation_attested=True,
        )
    )
    for e, d in zip(emps_b, decls_b):
        ledger_b.upsert_employee(e)
        ledger_b.record_declaration(f"DB-{e.employee_id}", d)

    trips_b: list[MileageTrip] = []
    for m in range(1, 13):
        for e in emps_b:
            if e.hire_date > date(2026, m, 28):
                continue
            if e.termination_date is not None and e.termination_date < date(2026, m, 1):
                continue
            day_t = 18 if e.employee_id == "MAIN_E6" and m == 10 else 10
            trips_b.append(
                MileageTrip(
                    trip_id=f"GB-{e.employee_id}-{m:02d}",
                    employee_id=e.employee_id,
                    trip_date=date(2026, m, day_t),
                    submitted_date=date(2026, m, day_t + 1),
                    origin="HQ",
                    destination="Site",
                    business_purpose="Client visit",
                    miles=Decimal("450.00"),
                )
            )
    ledger_b.record_trips(trips_b)

    for m in range(1, 10):
        c_ok = ledger_b.close_month("MAIN", f"2026-{m:02d}", store)
        assert c_ok["plan_compliant"] is True

    c_oct = ledger_b.close_month("MAIN", "2026-10", store)
    assert c_oct["plan_compliant"] is False
    assert c_oct["form_941x_recommended"] is True
    assert c_oct["prior_quarters_affected"] == [1, 2, 3]


def test_finding_3_statutory_95pct_local_ceiling_portland(tmp_path: Path) -> None:
    """#3: $40,000 invoice in Portland 97201 ($200 local tax -> $40,200 local total -> $38,190 cap) fails at $40k and passes at $38,190."""
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    std_portland = StandardAutomobile(
        id="portland_40k",
        year=2026,
        make="Ford",
        model="Edge",
        vehicle_class="compact_suv",
        msrp=Decimal("42000.00"),
        invoice_price=Decimal("40000.00"),
        fuel_type="gasoline",
        epa_combined_mpg=Decimal("26.0"),
    )
    emps, decls = _clean_employees_and_decls(
        5, city="Portland", state="OR", zip_code="97201", veh_cost=Decimal("40000.00")
    )
    msum = {
        e.employee_id: EmployeeMileageSummary(
            employee_id=e.employee_id,
            total_submitted_trips=10,
            valid_trip_count=10,
            rejected_trip_count=0,
            substantiated_business_miles=Decimal("15000"),
            h1_substantiated_miles=Decimal("7500"),
            h2_substantiated_miles=Decimal("7500"),
            rejected_miles=Decimal("0"),
            required_min_miles=Decimal("5000"),
            meets_min_mileage=True,
            pacing_alert=False,
            odometer_consistent=True,
        )
        for e in emps
    }

    # Fails §6.02(6) 95% local ceiling even though $40,000 << $61,300 federal cap
    prog_over = FavrProgramConfig(
        program_name="Portland Over 95%",
        tax_year=2026,
        standard_vehicle_id="custom",
        custom_standard_auto=std_portland,
    )
    rate_over = calculate_driver_rate(prog_over, emps[0], store)
    assert rate_over.breakdown.local_standard_auto_cost == Decimal("40200.00")
    assert rate_over.breakdown.local_standard_auto_ceiling == Decimal("38190.00")
    assert rate_over.breakdown.standard_auto_cost == Decimal("38190.00")

    rep_over = evaluate_program_compliance(prog_over, emps, decls, msum, store)
    assert rep_over.plan_compliant is False
    assert any(v.rule_id == "IRS-6.02-MAX-STD-COST" for v in rep_over.violations)

    ledger = FavrLedger(tmp_path / "portland.sqlite")
    ledger.upsert_program("MAIN", prog_over)
    for e, d in zip(emps, decls):
        ledger.upsert_employee(e)
        ledger.record_declaration(f"D-{e.employee_id}", d)
    c_over = ledger.close_month("MAIN", "2026-01", store)
    assert c_over["plan_compliant"] is False

    # Passes when chosen standard auto cost respects the $38,190 local 95% ceiling
    prog_ok = prog_over.model_copy(update={"standard_auto_cost_override": Decimal("38190.00")})
    assert evaluate_program_compliance(prog_ok, emps, decls, msum, store).plan_compliant is True
    ledger_ok = FavrLedger(tmp_path / "portland_ok.sqlite")
    ledger_ok.upsert_program("MAIN", prog_ok)
    for e, d in zip(emps, decls):
        ledger_ok.upsert_employee(e)
        ledger_ok.record_declaration(f"D-{e.employee_id}", d)
    assert ledger_ok.close_month("MAIN", "2026-01", store)["plan_compliant"] is True


def test_finding_4_annual_vin_renewal_preserves_first_year_basis(tmp_path: Path) -> None:
    """#4: Normal 2026 renewal of same VIN resolves 2025 $30,000 basis & $28,000 cost-as-new server-side."""
    svc = FavrPortalService(tmp_path / "renewal.sqlite")
    svc.auth.create_user("ADM", "adm@test.com", "admin")
    tok = _admin_bearer(svc)
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    std_2025 = StandardAutomobile(
        id="std25", year=2025, make="Toyota", model="RAV4", vehicle_class="compact_suv",
        msrp=Decimal("30000.00"), fuel_type="gasoline", epa_combined_mpg=Decimal("30.0"),
    )
    prog_2025 = FavrProgramConfig(
        program_name="Renewal Fleet", tax_year=2025, standard_vehicle_id="custom", custom_standard_auto=std_2025
    )
    emps, _ = _clean_employees_and_decls(5)
    svc.setup_program_and_roster(tok, "MAIN", prog_2025, emps)

    vins = [compute_vin_with_check_digit(f"2T3P1RFV0PW{i:06d}") for i in range(1, 6)]
    for e, vin in zip(emps, vins):
        pdf_25 = _make_dec_pdf(tmp_path / f"dec25_{e.employee_id}.pdf", vin, eff_date="2025-01-01", exp_date="2025-12-31")
        r25 = svc.driver_onboard_section_606(
            tok,
            program_id="MAIN",
            employee_id=e.employee_id,
            vin=vin,
            make="Toyota",
            model="RAV4",
            model_year=2024,
            purchase_or_cap_cost=Decimal("21000.00"),
            cost_as_new=Decimal("28000.00"),
            odometer_reading=18000,
            dec_page_pdf_bytes=pdf_25,
            signer_name=e.name,
            submitted_date=date(2025, 1, 5),
            coverage_start_date=date(2025, 1, 1),
            declaration_type="initial",
        )
        assert r25["compliant_on_submission"] is True

    # 2026 standard vehicle increases to $35,000 (90% = $31,500 > $28,000, yet 2025 basis is $27,000)
    prog_2026 = FavrProgramConfig(
        program_name="Renewal Fleet",
        tax_year=2026,
        standard_vehicle_id="custom",
        custom_standard_auto=std_2025.model_copy(update={"id": "std26", "year": 2026, "msrp": Decimal("35000.00")}),
    )
    svc.ledger.upsert_program("MAIN", prog_2026)

    for e, vin in zip(emps, vins):
        pdf_26 = _make_dec_pdf(tmp_path / f"dec26_{e.employee_id}.pdf", vin, exp_date="2026-12-31")
        # Renewal WITHOUT explicit first_allowance_year / first_year_standard_auto_cost / cost_as_new
        r26 = svc.driver_onboard_section_606(
            tok,
            program_id="MAIN",
            employee_id=e.employee_id,
            vin=vin,
            make="Toyota",
            model="RAV4",
            model_year=2024,
            purchase_or_cap_cost=Decimal("21000.00"),
            odometer_reading=32000,
            dec_page_pdf_bytes=pdf_26,
            signer_name=e.name,
            submitted_date=date(2026, 1, 5),
            coverage_start_date=date(2026, 1, 1),
            declaration_type="annual",
        )
        assert r26["cost_meets_90pct"] is True
        assert r26["compliant_on_submission"] is True

    jan_close = svc.ledger.close_month("MAIN", "2026-01", store)
    assert jan_close["plan_compliant"] is True
    portal_html = (Path(sys.modules["openfavr.web"].__file__ if "openfavr.web" in sys.modules else __import__("openfavr.web", fromlist=["app"]).__file__).resolve().parent / "templates" / "portal.html").read_text(encoding="utf-8")
    assert 'id="dCostAsNew"' in portal_html


def test_finding_5_mileage_intake_unknown_employee_commuting_and_stale_cutoff(tmp_path: Path) -> None:
    """#5: Unknown employee ID, commuting/unknown categories, and missing submitted_date (>60d old) produce 0 valid miles."""
    svc = FavrPortalService(tmp_path / "intake.sqlite")
    svc.auth.create_user("ADM", "adm@test.com", "admin")
    tok = _admin_bearer(svc)
    prog = FavrProgramConfig(program_name="Intake", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    emps, decls = _clean_employees_and_decls(5)
    svc.setup_program_and_roster(tok, "MAIN", prog, emps)
    for d in decls:
        svc.ledger.record_declaration(f"D-{d.employee_id}", d)

    # 1. Unknown employee ID
    csv_unknown = (
        "employee_id,trip_date,submitted_date,origin,destination,business_purpose,miles,classification\n"
        "UNKNOWN,2026-12-01,2026-12-02,HQ,Client,Sales visit,17,business\n"
    )
    res_unknown = svc.driver_upload_mileage_csv(tok, "MAIN", "UNKNOWN", csv_unknown, as_of_date=date(2026, 12, 7))
    assert res_unknown["valid_trip_count"] == 0
    assert any(i["rule_id"] == "ROSTER-UNKNOWN-EMP" for i in res_unknown["issues"])

    # 2. Commuting / unknown classification
    csv_commute = (
        "employee_id,trip_date,submitted_date,origin,destination,business_purpose,miles,classification\n"
        "MAIN_E1,2026-12-01,2026-12-02,Home,HQ,Drive in,12,commuting\n"
        "MAIN_E1,2026-12-02,2026-12-03,HQ,Site,Other,14,unverified_tag\n"
    )
    res_commute = svc.driver_upload_mileage_csv(tok, "MAIN", "MAIN_E1", csv_commute, as_of_date=date(2026, 12, 7))
    assert res_commute["valid_trip_count"] == 0

    # 3. Missing submitted_date on Jan 15 trip uploaded Dec 7 (326 days later -> fails 60-day safe harbor)
    csv_stale = (
        "employee_id,trip_date,origin,destination,business_purpose,miles,classification\n"
        "MAIN_E1,2026-01-15,HQ,Client,Q1 visit,32,business\n"
    )
    res_stale = svc.driver_upload_mileage_csv(tok, "MAIN", "MAIN_E1", csv_stale, as_of_date=date(2026, 12, 7))
    assert res_stale["valid_trip_count"] == 0
    assert len(svc.ledger.list_trips(tax_year=2026, employee_id="MAIN_E1")) == 0


def test_finding_6_and_15_production_mode_requires_pii_key_and_32char_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#6 & #15: OPENFAVR_PRODUCTION=1 blocks /ready (503) and /api/portal/setup (503) without PII key or >=32-char signing secret."""
    client = TestClient(app)
    monkeypatch.setenv("OPENFAVR_PRODUCTION", "1")
    monkeypatch.setenv("OPENFAVR_PORTAL_DB", str(tmp_path / "prod.sqlite"))

    # Empty PII key + valid secret -> /ready and setup must fail 503
    monkeypatch.delenv("OPENFAVR_PII_KEY", raising=False)
    monkeypatch.setenv("OPENFAVR_DOWNLOAD_SECRET", "a" * 32)
    assert client.get("/ready").status_code == 503
    r_setup_no_pii = client.post(
        "/api/portal/setup",
        json={"admin_email": "cfo@test.local", "admin_password": "StrongPassword2026!", "load_demo_fleet": True},
    )
    assert r_setup_no_pii.status_code == 503

    # Valid PII key + 1-char download secret -> /ready 503 and DownloadSigner raises RuntimeError
    monkeypatch.setenv("OPENFAVR_PII_KEY", PiiVault.generate_key())
    monkeypatch.setenv("OPENFAVR_DOWNLOAD_SECRET", "x")
    with pytest.raises(RuntimeError, match="32 characters"):
        DownloadSigner.from_env()
    assert client.get("/ready").status_code == 503

    # Valid PII key + 32-char secret -> /ready 200 & ready=True & pii_encryption_configured=True
    monkeypatch.setenv("OPENFAVR_DOWNLOAD_SECRET", "x" * 32)
    r_ok = client.get("/ready")
    assert r_ok.status_code == 200
    assert r_ok.json()["pii_encryption_configured"] is True


def test_finding_7_verified_restore_artifacts_and_policy_bound_deterministic_pdfs(tmp_path: Path) -> None:
    """#7: Encrypted backup bundles & restores export artifacts to fresh volumes and freezes close-time policy for Plan PDFs."""
    vault = PiiVault(PiiVault.generate_key(), key_id="v31")
    src_db = tmp_path / "src" / "portal.sqlite"
    src_exp = tmp_path / "src" / "exports"
    svc = FavrPortalService(src_db, pii_vault=vault)
    svc.auth.create_user("ADM", "adm@test.com", "admin")
    tok = _admin_bearer(svc)
    prog_v1 = FavrProgramConfig(program_name="Original Fleet 2026", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    emps, decls = _clean_employees_and_decls(5)
    svc.setup_program_and_roster(tok, "MAIN", prog_v1, emps)
    for d in decls:
        svc.ledger.record_declaration(f"D-{d.employee_id}", d)

    c1 = svc.admin_close_month_and_export(tok, "MAIN", "2026-01", export_dir=src_exp)
    plan_p1 = Path(c1["exports"]["plan_pdf"])
    plan_sha1 = hashlib.sha256(plan_p1.read_bytes()).hexdigest()

    # Deterministic PDF generation + policy snapshot freeze check
    svc.ledger.upsert_program("MAIN", prog_v1.model_copy(update={"program_name": "Mutated Midyear Fleet"}))
    regen_res = svc.regenerate_period_exports(tok, "MAIN", "2026-01", export_dir=tmp_path / "regen_exp")
    regen_plan = Path(regen_res["exports"]["plan_pdf"])
    assert hashlib.sha256(regen_plan.read_bytes()).hexdigest() == plan_sha1
    doc = pymupdf.open(str(regen_plan))
    txt = "\n".join(p.get_text("text") for p in doc)
    doc.close()
    assert "Original Fleet 2026" in txt
    assert "Mutated Midyear Fleet" not in txt

    # Encrypted backup & fresh-volume restore preserves all registered downloads cleanly
    bdir = tmp_path / "backup"
    bmeta = create_verified_backup(src_db, bdir, pii_vault=vault)
    assert bmeta["artifact_count"] == 5

    fresh_db = tmp_path / "fresh_vol" / "portal.sqlite"
    fresh_exp = tmp_path / "fresh_vol" / "exports"
    rmeta = restore_verified_backup(bdir, fresh_db, pii_vault=vault, restore_export_dir=fresh_exp)
    assert rmeta["restored_artifacts"] == 5

    restored_svc = FavrPortalService(fresh_db, pii_vault=vault)
    restored_art = restored_svc.download_artifact(tok, "ART-2026-01-plan")
    assert hashlib.sha256(restored_art["content_bytes"]).hexdigest() == plan_sha1


def test_finding_8_biweekly_cadence_dated_section_607_installments(tmp_path: Path) -> None:
    """#8: Biweekly programs emit dated per-installment §6.07 depreciation entries summing exact annual totals."""
    ledger = FavrLedger(tmp_path / "biweekly.sqlite")
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    prog = FavrProgramConfig(
        program_name="Biweekly Fleet",
        tax_year=2026,
        standard_vehicle_id="ford_f150_xl_2026",
        payment_cadence="biweekly",
        retention_years=5,
    )
    ledger.upsert_program("MAIN", prog)
    emps, decls = _clean_employees_and_decls(5, veh_cost=Decimal("40000.00"))
    emps[0].hire_date = date(2026, 1, 10)  # Partial first pay period
    decls[0] = decls[0].model_copy(update={"declaration_type": "initial", "coverage_start_date": date(2026, 1, 10)})
    for e, d in zip(emps, decls):
        ledger.upsert_employee(e)
        ledger.record_declaration(f"D-{e.employee_id}", d)

    trips = [
        MileageTrip(
            trip_id=f"BW-{e.employee_id}-{m:02d}",
            employee_id=e.employee_id,
            trip_date=date(2026, m, 15),
            submitted_date=date(2026, m, 16),
            origin="HQ",
            destination="Field",
            business_purpose="Field service",
            miles=Decimal("1000"),
        )
        for m in range(1, 13)
        for e in emps
    ]
    ledger.record_trips(trips)
    for m in range(1, 13):
        ledger.close_month("MAIN", f"2026-{m:02d}", store)

    w2_e1 = [w for w in ledger.annual_w2_summary(2026) if w["employee_id"] == "MAIN_E1"][0]
    sched = w2_e1["period_depreciation_schedule"]
    boundary = w2_e1.get("next_year_pay_boundary_accrual")
    assert len(sched) == 26
    assert len({item["payment_date"] for item in sched}) == 26
    assert all(item["cadence"] == "biweekly" and "payment_date" in item for item in sched)
    bound_fix = Decimal(boundary["fixed_paid"]) if boundary else Decimal("0.00")
    bound_dep = Decimal(boundary["depreciation_in_fixed"]) if boundary else Decimal("0.00")
    assert q_cent(sum((Decimal(i["fixed_paid"]) for i in sched), Decimal("0.00")) + bound_fix) == Decimal(w2_e1["annual_fixed_paid"])
    assert q_cent(sum((Decimal(i["depreciation_in_fixed"]) for i in sched), Decimal("0.00")) + bound_dep) == Decimal(
        w2_e1["annual_depreciation_in_fixed"]
    )
    pdf_607 = render_section_607_pdf(prog, w2_e1, tmp_path / "bw_607.pdf")
    doc = pymupdf.open(str(pdf_607))
    txt = "\n".join(p.get_text("text") for p in doc)
    doc.close()
    assert "biweekly paid " in txt


def test_finding_9_10_16_xray_dated_rates_dec1_proration_and_excel_parity() -> None:
    """#9, #10, #16: X-Ray uses dated Feb ($0.725) vs Aug ($0.760) caps, Dec 1 exact 1/12 schedule, and $0.00 Excel formula parity."""
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    one_driver_csv = (
        "employee_id,name,city,state,zip_code,hire_date,projected_annual_business_miles,current_monthly_allowance\n"
        "X1,Solo Driver,Dallas,TX,75201,2026-01-01,12000,700.00\n"
    )
    feb_logs = "\n".join(
        ["trip_id,employee_id,trip_date,submitted_date,origin,destination,business_purpose,miles,classification"]
        + [f"F{i},X1,2026-02-{i+1:02d},2026-02-{i+2:02d},A,B,Sales,100,business" for i in range(1, 11)]
    )
    aug_logs = "\n".join(
        ["trip_id,employee_id,trip_date,submitted_date,origin,destination,business_purpose,miles,classification"]
        + [f"A{i},X1,2026-08-{i+1:02d},2026-08-{i+2:02d},A,B,Sales,100,business" for i in range(1, 11)]
    )
    x_feb = run_shadow_xray(one_driver_csv, "flat_allowance", store, mileage_logs_csv=feb_logs, allow_file_path=False)
    x_aug = run_shadow_xray(one_driver_csv, "flat_allowance", store, mileage_logs_csv=aug_logs, allow_file_path=False)
    feb_tf = Decimal(x_feb["driver_rows"][0]["openfavr_annual_payout"]) - Decimal(x_feb["driver_rows"][0]["proposed_taxable"])
    aug_tf = Decimal(x_aug["driver_rows"][0]["openfavr_annual_payout"]) - Decimal(x_aug["driver_rows"][0]["proposed_taxable"])
    assert feb_tf == Decimal("725.00")
    assert aug_tf == Decimal("760.00")

    dec1_csv = (
        "employee_id,name,city,state,zip_code,hire_date,projected_annual_business_miles,current_monthly_allowance\n"
        "D1,Dec Hire,San Francisco,CA,94107,2026-12-01,15000,700.00\n"
    )
    x_dec1 = run_shadow_xray(dec1_csv, "flat_allowance", store, allow_file_path=False)
    assert Decimal(x_dec1["summary"]["current_reimbursement_paid"]) == Decimal("700.00")
    assert Decimal(x_dec1["summary"]["current_total_employer_cost"]) == Decimal("753.55")
    assert int(x_dec1["driver_rows"][0]["annual_miles"]) == 1250

    demo_csv = (resolve_demo_dir() / "roster.csv").read_text(encoding="utf-8")
    x_demo = run_shadow_xray(demo_csv, "flat_allowance", store, allow_file_path=False)
    for row in x_demo["driver_rows"]:
        excel_formula_val = q_cent(
            Decimal(row["openfavr_monthly_fixed"]) * Decimal("12") * Decimal(row["proration_factor"])
            + Decimal(row["annual_miles"]) * Decimal(row["openfavr_variable_rate"])
        )
        assert excel_formula_val == Decimal(row["openfavr_annual_payout"])


def test_finding_11_pending_insurance_hold_policy_and_vendor_exclusion(tmp_path: Path) -> None:
    """#11: hold_payment_on_pending_review=True holds cash payout while preserving independently approved §2802 claims."""
    svc = FavrPortalService(tmp_path / "hold.sqlite")
    svc.auth.create_user("ADM", "adm@test.com", "admin")
    tok = _admin_bearer(svc)
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    prog = FavrProgramConfig(program_name="Hold Plan", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    emps, decls = _clean_employees_and_decls(5)
    svc.setup_program_and_roster(tok, "MAIN", prog, emps)
    for d in decls[:-1]:
        svc.ledger.record_declaration(f"D-{d.employee_id}", d)

    # 5th driver submits mismatched future Dec Page -> enters pending review queue
    vin_e5 = compute_vin_with_check_digit("2T3P1RFV0PW000005")
    wrong_pdf = _make_dec_pdf(tmp_path / "wrong.pdf", compute_vin_with_check_digit("1FTFW1E8XPK000099"), exp_date="2026-12-31")
    svc.driver_onboard_section_606(
        tok, "MAIN", "MAIN_E5", vin_e5, "Toyota", "RAV4", 2025, Decimal("31500.00"), 12000, wrong_pdf, "Driver E5",
        submitted_date=date(2026, 1, 5), coverage_start_date=date(2026, 1, 1),
    )
    # Approved §2802 shortfall claim stays payable cleanly
    svc.ledger.record_shortfall_claim(
        "CLM-H1", "MAIN_E5", "2026-01", "CA", Decimal("250.00"), Decimal("150.00"), "REC-1", status="approved"
    )

    res = svc.admin_close_month_and_export(
        tok, "MAIN", "2026-01", export_dir=tmp_path / "exp", store_override=store, hold_payment_on_pending_review=True
    )
    assert res["close"]["qualifying_count"] == 4
    items = {i["employee_id"]: i for i in svc.ledger.get_period_line_items("2026-01")}
    assert items["MAIN_E5"]["fixed_paid"] == "0.00"
    assert items["MAIN_E5"]["tax_free_reimbursement"] == "150.00"
    assert "POLICY-HOLD-PENDING-INSURANCE-REVIEW" in json.loads(items["MAIN_E5"]["reasons_json"])

    # Confirm 0.00 cash row excluded from vendor CSVs cleanly
    export_gusto_csv([items["MAIN_E5"] | {"tax_free_reimbursement": "0.00", "taxable_high_mileage_wages": "0.00", "taxable_noncompliant_excess": "0.00"}], tmp_path / "g.csv")
    export_adp_csv([items["MAIN_E5"] | {"tax_free_reimbursement": "0.00", "taxable_high_mileage_wages": "0.00", "taxable_noncompliant_excess": "0.00"}], tmp_path / "a.csv")
    export_rippling_csv([items["MAIN_E5"] | {"tax_free_reimbursement": "0.00", "taxable_high_mileage_wages": "0.00", "taxable_noncompliant_excess": "0.00"}], tmp_path / "r.csv")
    for fn in ("g.csv", "a.csv", "r.csv"):
        lines = (tmp_path / fn).read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 1


def test_finding_12_plan_pdf_contains_policy_terms_and_covenant(tmp_path: Path) -> None:
    """#12: Monthly Plan Document PDF contains retention, mileage assumptions, cadence, insurance limits & full covenant."""
    svc = FavrPortalService(tmp_path / "planpdf.sqlite")
    svc.auth.create_user("ADM", "adm@test.com", "admin")
    tok = _admin_bearer(svc)
    prog = FavrProgramConfig(
        program_name="Pickup Biweekly Plan",
        tax_year=2026,
        standard_vehicle_id="ford_f150_xl_2026",
        retention_years=5,
        projected_annual_business_miles=20000,
        projected_total_annual_miles=24000,
        payment_cadence="biweekly",
        required_insurance_limits="100/300/100",
    )
    emps, decls = _clean_employees_and_decls(5, veh_cost=Decimal("40000.00"))
    svc.setup_program_and_roster(tok, "MAIN", prog, emps)
    for d in decls:
        svc.ledger.record_declaration(f"D-{d.employee_id}", d)
    c1 = svc.admin_close_month_and_export(tok, "MAIN", "2026-01", export_dir=tmp_path / "exp")
    doc = pymupdf.open(c1["exports"]["plan_pdf"])
    txt = " ".join(" ".join(p.get_text("text") for p in doc).split())
    doc.close()
    assert "ford_f150_xl_2026" in txt
    assert "5 years" in txt
    assert "20,000" in txt
    assert "biweekly" in txt
    assert "100/300/100" in txt
    assert "taxable W-2 wages." in txt


def test_finding_13_action_link_scope_ui_and_zero_valid_trip_token_preservation(tmp_path: Path) -> None:
    """#13: Single-use mileage_upload link stays valid after rejected late trip and succeeds on valid retry."""
    portal_html = (Path(sys.modules["openfavr.web"].__file__ if "openfavr.web" in sys.modules else __import__("openfavr.web", fromlist=["app"]).__file__).resolve().parent / "templates" / "portal.html").read_text(encoding="utf-8")
    assert 'id="actType"' in portal_html
    assert 'id="actEmail"' in portal_html

    svc = FavrPortalService(tmp_path / "tok_retry.sqlite")
    svc.auth.create_user("ADM", "adm@test.com", "admin")
    tok = _admin_bearer(svc)
    prog = FavrProgramConfig(program_name="Link Plan", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    emps, decls = _clean_employees_and_decls(1)
    svc.setup_program_and_roster(tok, "MAIN", prog, emps)
    svc.ledger.record_declaration("D-1", decls[0])

    issued = svc.issue_driver_action_link(tok, "MAIN_E1", "mileage_upload", driver_email="e1@test.com")
    link_tok = issued["action_token"]

    late_csv = (
        "employee_id,trip_date,submitted_date,origin,destination,business_purpose,miles,classification\n"
        "MAIN_E1,2026-01-05,2026-06-01,HQ,Client,Late trip,25,business\n"
    )
    res_late = svc.submit_mileage_via_action_token(link_tok, late_csv, as_of_date=date(2026, 6, 5))
    assert res_late["valid_count"] == 0
    assert res_late["token_consumed"] is False

    # Same single-use token must still work for valid submission
    ok_csv = (
        "employee_id,trip_date,submitted_date,origin,destination,business_purpose,miles,classification\n"
        "MAIN_E1,2026-06-03,2026-06-05,HQ,Client,On time trip,25,business\n"
    )
    res_ok = svc.submit_mileage_via_action_token(link_tok, ok_csv, as_of_date=date(2026, 6, 5))
    assert res_ok["valid_count"] == 1
    assert res_ok["token_consumed"] is True

    # Replay now blocked
    with pytest.raises(Exception, match="already been used"):
        svc.submit_mileage_via_action_token(link_tok, ok_csv, as_of_date=date(2026, 6, 5))


def test_finding_14_worker_heartbeat_compose_health_and_multistate_exit(tmp_path: Path) -> None:
    """#14: Worker writes .worker_heartbeat.json, compose overrides worker healthcheck, build-multistate fails on error without --allow-partial."""
    db_file = tmp_path / "worker.sqlite"
    svc = FavrPortalService(db_file)
    svc.auth.create_user("ADM", "adm@test.com", "admin")
    tok = _admin_bearer(svc)
    emps, _ = _clean_employees_and_decls(5)
    svc.setup_program_and_roster(
        tok, "MAIN", FavrProgramConfig(program_name="W Plan", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026"), emps
    )
    wres = run_worker_cycle(db_path=db_file, as_of_date=date(2026, 1, 15))
    assert wres["status"] == "ok"
    hb = json.loads((tmp_path / ".worker_heartbeat.json").read_text(encoding="utf-8"))
    assert hb["status"] == "ok" and float(hb["epoch"]) > 0

    for cname in ("docker-compose.yml", "docker-compose.prod.yml"):
        ctext = (REPO_ROOT / cname).read_text(encoding="utf-8")
        assert ".worker_heartbeat.json" in ctext

    raw_root = tmp_path / "raw_filings"
    (raw_root / "NY").mkdir(parents=True)
    (raw_root / "NY" / "corrupt.pdf").write_bytes(b"not a valid pdf")
    runner = CliRunner()
    res_fail = runner.invoke(
        cli_main,
        ["ratebook", "build-multistate", "--raw-root", str(raw_root), "--db", str(tmp_path / "rb.sqlite")],
    )
    assert res_fail.exit_code == 1
    res_allow = runner.invoke(
        cli_main,
        ["ratebook", "build-multistate", "--raw-root", str(raw_root), "--db", str(tmp_path / "rb.sqlite"), "--allow-partial"],
    )
    assert res_allow.exit_code == 0


def test_finding_17_18_local_date_cli_web_roster_error_docs_and_export_links() -> None:
    """#17 & #18: localIsoDate() in portal.html, clickable export links, openfavr web alias, descriptive roster errors, deployment docs."""
    portal_html = (Path(sys.modules["openfavr.web"].__file__ if "openfavr.web" in sys.modules else __import__("openfavr.web", fromlist=["app"]).__file__).resolve().parent / "templates" / "portal.html").read_text(encoding="utf-8")
    assert "localIsoDate()" in portal_html
    assert "toISOString().slice(0, 10)" not in portal_html
    assert "/api/portal/exports/" in portal_html

    runner = CliRunner()
    res_web = runner.invoke(cli_main, ["web", "--help"])
    assert res_web.exit_code == 0

    with pytest.raises(ValueError, match="missing required columns.*employee_id"):
        load_roster_csv_text("bad_col1,bad_col2\n1,2\n")

    dep_md = (REPO_ROOT / "docs" / "deployment.md").read_text(encoding="utf-8")
    assert "OPENFAVR_DOWNLOAD_SECRET" in dep_md

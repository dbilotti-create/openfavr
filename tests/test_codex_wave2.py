"""Wave 2 Release-Readiness Tests: Payroll, Tax, Statutory IRS §6 & W-2 Box 12L Correctness."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pymupdf
import pytest
from starlette.datastructures import UploadFile

from openfavr.compliance import evaluate_program_compliance
from openfavr.data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotStore
from openfavr.dec_page_parser import (
    compute_vin_with_check_digit,
    generate_sample_dec_page_pdf,
    parse_insurance_dec_page_pdf,
)
from openfavr.exporters import export_w2_box12l_csv
from openfavr.ledger import FavrLedger, PeriodAlreadyClosedError, canonical_period_ym
from openfavr.mileage_validator import audit_mileage_logs, parse_mileage_csv
from openfavr.models import (
    Employee,
    EmployeeMileageSummary,
    FavrProgramConfig,
    Locality,
    MileageTrip,
    StandardAutomobile,
    VehicleDeclaration,
    q_cent,
)
from openfavr.pdf_renderer import render_section_607_pdf
from openfavr.portal import FavrPortalService
from openfavr.web import (
    ClosePreviewRequest,
    PortalCloseMonthRequest,
    PortalSection606Request,
    api_action_upload,
    api_portal_admin_close_month,
    api_portal_admin_close_preview,
    api_portal_driver_section_606,
)


def _admin_tok(svc: FavrPortalService, email: str = "adm@test.com") -> str:
    ml = svc.auth.issue_magic_link(email)
    tok, _ = svc.auth.exchange_magic_link(ml)
    return tok


def _clean_fleet(n: int = 5, program_id: str = "MAIN", state: str = "TX") -> tuple[list[Employee], list[VehicleDeclaration]]:
    emps: list[Employee] = []
    decls: list[VehicleDeclaration] = []
    city = "San Francisco" if state == "CA" else "Dallas"
    zip_c = "94107" if state == "CA" else "75201"
    for i in range(1, n + 1):
        eid = f"{program_id}_E{i}"
        emps.append(
            Employee(
                employee_id=eid,
                name=f"Driver {eid}",
                residence=Locality(city=city, state=state, zip_code=zip_c),
                driving_territory=Locality(city=city, state=state, zip_code=zip_c),
                hire_date=date(2025, 1, 1),
                program_id=program_id,
            )
        )
        decls.append(
            VehicleDeclaration(
                employee_id=eid,
                declaration_type="annual",
                submitted_date=date(2026, 1, 5),
                coverage_start_date=date(2026, 1, 1),
                make="Toyota",
                model="RAV4",
                model_year=2025,
                vin=compute_vin_with_check_digit(f"1FA6P8CF0H5300{i:03d}"[:17]),
                purchase_or_cap_cost=Decimal("31500.00"),
                insurance_limits_verified=True,
                policy_expiration_date=date(2026, 12, 31),
                odometer_reading=12000,
                no_prohibited_depreciation_attested=True,
            )
        )
    return emps, decls


def test_1_canonical_period_uniqueness_and_concurrent_close(tmp_path: Path) -> None:
    """#1: Canonical YYYY-MM blocks 2026-1 vs 2026-01 double closes and detects DB collisions."""
    assert canonical_period_ym("2026-1") == "2026-01"
    with pytest.raises(ValueError):
        canonical_period_ym("2026-13")

    db_file = tmp_path / "canon.sqlite"
    ledger = FavrLedger(db_file)
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    ledger.upsert_program(
        "MAIN",
        FavrProgramConfig(program_name="Canon", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026"),
    )
    emps, decls = _clean_fleet(5)
    for e, d in zip(emps, decls):
        ledger.upsert_employee(e)
        ledger.record_declaration(f"D-{e.employee_id}", d)

    def _race(spelling: str) -> str:
        try:
            res = FavrLedger(db_file).close_month("MAIN", spelling, store)
            return f"ok:{res['period_ym']}"
        except PeriodAlreadyClosedError:
            return "dup"

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(_race, ["2026-01", "2026-1"] * 4))

    assert outcomes.count("ok:2026-01") == 1
    assert outcomes.count("dup") == 7
    q1 = ledger.quarterly_941_summary(2026, 1)
    assert q1["months_closed"] == ["2026-01"]

    # Legacy DB with pre-existing 2026-01 + 2026-1 collision fails migration cleanly
    bad_db = tmp_path / "legacy_dup.sqlite"
    conn = sqlite3.connect(str(bad_db))
    conn.execute(
        """
        CREATE TABLE period_closes (
            period_ym TEXT PRIMARY KEY, tax_year INTEGER, quarter INTEGER,
            snapshot_id TEXT, snapshot_sha256 TEXT, plan_compliant INTEGER,
            qualifying_count INTEGER, total_tax_free TEXT, total_taxable_wages TEXT,
            total_true_up TEXT, total_employer_fica TEXT, seal_sha256 TEXT
        )
        """
    )
    row = ("2026-01", 2026, 1, "s", "h", 1, 5, "100.00", "0.00", "0.00", "0.00", "abc")
    conn.execute("INSERT INTO period_closes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
    conn.execute("INSERT INTO period_closes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", ("2026-1",) + row[1:])
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match="duplicate period closes"):
        FavrLedger(bad_db)


def test_2_preview_vs_close_policy_parity_and_seal_check(tmp_path: Path) -> None:
    """#2: Approved preview policy & seal match posted close to the penny; stale seal aborts."""
    db_file = str(tmp_path / "parity.sqlite")
    svc = FavrPortalService(db_file)
    svc.auth.create_user("ADM", "adm@test.com", "admin")
    tok = f"Bearer {_admin_tok(svc)}"
    prog = FavrProgramConfig(program_name="CA Parity", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    emps, decls = _clean_fleet(5, state="CA")
    emps[0].projected_annual_business_miles = 19000
    emps[0].projected_total_annual_miles = 20000
    svc.setup_program_and_roster(tok, "MAIN", prog, emps)
    for d in decls:
        svc.ledger.record_declaration(f"D-{d.employee_id}", d)

    preview = api_portal_admin_close_preview(
        ClosePreviewRequest(program_id="MAIN", period_ym="2026-01", db_path=db_file),
        authorization=tok,
    )
    proj = preview["step3_projected_close"]
    assert Decimal(proj["total_auto_healed_2802"]) > Decimal("0.00")

    with pytest.raises(Exception, match="seal mismatch"):
        api_portal_admin_close_month(
            PortalCloseMonthRequest(
                program_id="MAIN",
                period_ym="2026-01",
                expected_seal_sha256="deadbeef",
                export_dir=str(tmp_path / "exp"),
                db_path=db_file,
            ),
            authorization=tok,
        )
    assert svc.ledger.list_period_closes() == []

    posted = api_portal_admin_close_month(
        PortalCloseMonthRequest(
            program_id="MAIN",
            period_ym="2026-01",
            expected_seal_sha256=proj["seal_sha256"],
            export_dir=str(tmp_path / "exp"),
            db_path=db_file,
        ),
        authorization=tok,
    )
    assert posted["close"]["seal_sha256"] == proj["seal_sha256"]
    assert posted["close"]["total_tax_free"] == proj["total_tax_free"]
    assert posted["close"]["total_true_up"] == proj["total_true_up"]


def test_3_idempotent_and_collision_safe_trip_identities(tmp_path: Path) -> None:
    """#3: Distinct headerless CSVs keep all trips, identical CSV is idempotent, owner collision blocked."""
    csv1 = "trip_date,origin,destination,business_purpose,miles\n2026-01-10,SF,SJ,Client QBR,10\n"
    csv2 = "trip_date,origin,destination,business_purpose,miles\n2026-01-12,SF,OAK,Site visit,20\n"

    ledger = FavrLedger(tmp_path / "trips.sqlite")
    t1 = parse_mileage_csv(csv1, default_employee_id="E1", allow_file_path=False)
    t1_dup = parse_mileage_csv(csv1, default_employee_id="E1", allow_file_path=False)
    t2 = parse_mileage_csv(csv2, default_employee_id="E1", allow_file_path=False)

    ledger.record_trips(t1)
    ledger.record_trips(t1_dup)
    assert len(ledger.list_trips(tax_year=2026, employee_id="E1")) == 1

    ledger.record_trips(t2)
    stored = ledger.list_trips(tax_year=2026, employee_id="E1")
    assert len(stored) == 2
    assert sum(t.miles for t in stored) == Decimal("30")

    # Cross-employee explicit trip_id collision preserves E1's trip
    ledger.record_trips(
        [
            MileageTrip(
                trip_id="EXPLICIT-1",
                employee_id="E1",
                trip_date=date(2026, 1, 14),
                submitted_date=date(2026, 1, 15),
                origin="SF",
                destination="PA",
                business_purpose="Owner E1 trip",
                miles=Decimal("15"),
            )
        ]
    )
    with pytest.raises(ValueError, match="Trip ID collision"):
        ledger.record_trips(
            [
                MileageTrip(
                    trip_id="EXPLICIT-1",
                    employee_id="E2",
                    trip_date=date(2026, 1, 14),
                    submitted_date=date(2026, 1, 15),
                    origin="SF",
                    destination="PA",
                    business_purpose="Hijack",
                    miles=Decimal("99"),
                )
            ]
        )
    owner_trips = [t for t in ledger.list_trips(tax_year=2026) if t.trip_id == "EXPLICIT-1"]
    assert len(owner_trips) == 1 and owner_trips[0].employee_id == "E1"


def test_4_multiprofile_unit_and_sequential_order(tmp_path: Path) -> None:
    """#4: Multi-profile close includes all active profiles; partial & out-of-order closes fail."""
    svc = FavrPortalService(tmp_path / "multi.sqlite")
    svc.auth.create_user("ADM", "adm@test.com", "admin")
    tok = _admin_tok(svc)
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    p1 = FavrProgramConfig(program_name="SUV", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    p2 = FavrProgramConfig(program_name="TRUCK", tax_year=2026, standard_vehicle_id="ford_f150_xl_2026")
    e1, d1 = _clean_fleet(3, program_id="SUV")
    e2, d2_raw = _clean_fleet(3, program_id="TRUCK")
    d2 = [d.model_copy(update={"purchase_or_cap_cost": Decimal("39800.00")}) for d in d2_raw]
    svc.setup_program_and_roster(tok, "SUV", p1, e1)
    svc.setup_program_and_roster(tok, "TRUCK", p2, e2)
    for d in d1 + d2:
        svc.ledger.record_declaration(f"D-{d.employee_id}", d)

    with pytest.raises(ValueError, match="multiple active profiles"):
        svc.admin_close_month_and_export(tok, "SUV", "2026-01", tmp_path / "e", store_override=store)

    with pytest.raises(ValueError, match="must be closed before closing 2026-03"):
        svc.ledger.close_month_multi_profile(["SUV", "TRUCK"], "2026-03", store)

    res = svc.admin_close_month_and_export(tok, "ALL", "2026-01", tmp_path / "e", store_override=store)
    assert res["close"]["total_employees"] == 6
    assert res["close"]["plan_compliant"] is True


def test_5_effective_dated_gaps_and_separate_populations() -> None:
    """#5: One-day coverage gap fails 5-person floor; shared 5-driver floor separates per-profile mgmt."""
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    prog = FavrProgramConfig(program_name="Gap Test", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    emps, decls = _clean_fleet(4)
    # 5th leaves June 30, 6th starts Aug 1 -> 31-day gap; even July 2 -> 1-day gap on July 1
    emps.append(
        Employee(
            employee_id="MAIN_E5", name="Leaver",
            residence=Locality(city="Dallas", state="TX"), driving_territory=Locality(city="Dallas", state="TX"),
            hire_date=date(2025, 1, 1), termination_date=date(2026, 6, 30),
        )
    )
    emps.append(
        Employee(
            employee_id="MAIN_E6", name="Replacer",
            residence=Locality(city="Dallas", state="TX"), driving_territory=Locality(city="Dallas", state="TX"),
            hire_date=date(2026, 7, 2),
        )
    )
    decls.extend([
        VehicleDeclaration(
            employee_id="MAIN_E5", declaration_type="annual", submitted_date=date(2026, 1, 5),
            coverage_start_date=date(2026, 1, 1), make="Toyota", model="RAV4", model_year=2025,
            purchase_or_cap_cost=Decimal("31500"), insurance_limits_verified=True,
            odometer_reading=10000, no_prohibited_depreciation_attested=True,
        ),
        VehicleDeclaration(
            employee_id="MAIN_E6", declaration_type="initial", submitted_date=date(2026, 7, 5),
            coverage_start_date=date(2026, 7, 2), make="Toyota", model="RAV4", model_year=2026,
            purchase_or_cap_cost=Decimal("31500"), insurance_limits_verified=True,
            odometer_reading=1000, no_prohibited_depreciation_attested=True,
        ),
    ])
    msum = {
        e.employee_id: EmployeeMileageSummary(
            employee_id=e.employee_id, total_submitted_trips=10, valid_trip_count=10, rejected_trip_count=0,
            substantiated_business_miles=Decimal("15000"), h1_substantiated_miles=Decimal("7500"),
            h2_substantiated_miles=Decimal("7500"), rejected_miles=Decimal("0"),
            required_min_miles=Decimal("5000"), meets_min_mileage=True, pacing_alert=False, odometer_consistent=True,
        )
        for e in emps
    }
    gap_rep = evaluate_program_compliance(prog, emps, decls, msum, store)
    assert gap_rep.plan_compliant is False
    assert gap_rep.min_simultaneous_qualifying == 4
    assert any(v.rule_id == "IRS-6.01-MIN-EMPLOYEES" for v in gap_rep.violations)

    # Shared payor pool: 4 in PA + 2 in PB = 6 payor-wide; non-mgmt in PB leaves Oct 31, replacer starts Nov 2
    # Payor count on Nov 1 stays 4 + 1 = 5 (>= 5), so PA passes while PB hits 1/1 = 100% management on Nov 1
    emps_a, decls_a = _clean_fleet(4, program_id="PA")
    emps_b, decls_b = _clean_fleet(2, program_id="PB")
    emps_b[0].is_management = True
    emps_b[1].is_management = False
    emps_b[1].termination_date = date(2026, 10, 31)
    emps_b.append(
        Employee(
            employee_id="PB_E3", name="Replacer B",
            residence=Locality(city="Dallas", state="TX"), driving_territory=Locality(city="Dallas", state="TX"),
            hire_date=date(2026, 11, 2), is_management=False, program_id="PB",
        )
    )
    decls_b.append(
        VehicleDeclaration(
            employee_id="PB_E3", declaration_type="initial", submitted_date=date(2026, 11, 5),
            coverage_start_date=date(2026, 11, 2), make="Toyota", model="RAV4", model_year=2026,
            purchase_or_cap_cost=Decimal("31500"), insurance_limits_verified=True,
            odometer_reading=1000, no_prohibited_depreciation_attested=True,
        )
    )
    all_emps = emps_a + emps_b
    msum_ab = {
        e.employee_id: EmployeeMileageSummary(
            employee_id=e.employee_id, total_submitted_trips=10, valid_trip_count=10, rejected_trip_count=0,
            substantiated_business_miles=Decimal("15000"), h1_substantiated_miles=Decimal("7500"),
            h2_substantiated_miles=Decimal("7500"), rejected_miles=Decimal("0"),
            required_min_miles=Decimal("5000"), meets_min_mileage=True, pacing_alert=False, odometer_consistent=True,
        )
        for e in all_emps
    }
    rep_a = evaluate_program_compliance(prog, emps_a, decls_a, msum_ab, store, payor_qualifying_employees=all_emps)
    rep_b = evaluate_program_compliance(prog, emps_b, decls_b, msum_ab, store, payor_qualifying_employees=all_emps)
    assert rep_a.plan_compliant is True
    assert rep_b.plan_compliant is False
    assert any(v.rule_id == "IRS-6.05-MAJORITY-MANAGEMENT" for v in rep_b.violations)


def test_6_separated_employee_december_mileage_reconciliation(tmp_path: Path) -> None:
    """#6: Mid-year termination with insufficient miles is reclassified taxable in December close."""
    ledger = FavrLedger(tmp_path / "sep.sqlite")
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    prog = FavrProgramConfig(program_name="Sep Test", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    ledger.upsert_program("MAIN", prog)
    emps, decls = _clean_fleet(6)
    emps[5].termination_date = date(2026, 6, 30)  # Leaves mid-year
    for e, d in zip(emps, decls):
        ledger.upsert_employee(e)
        ledger.record_declaration(f"D-{e.employee_id}", d)

    trips: list[MileageTrip] = []
    for m in range(1, 13):
        for idx, e in enumerate(emps, start=1):
            if idx == 6 and m > 6:
                continue
            mi = Decimal("150") if idx == 6 else Decimal("1250")
            trips.append(
                MileageTrip(
                    trip_id=f"TR-{e.employee_id}-{m:02d}",
                    employee_id=e.employee_id,
                    trip_date=date(2026, m, 15),
                    submitted_date=date(2026, m, 16),
                    origin="HQ",
                    destination="Client",
                    business_purpose="Sales call",
                    miles=mi,
                )
            )
    ledger.record_trips(trips)
    for m in range(1, 13):
        ledger.close_month("MAIN", f"2026-{m:02d}", store)

    dec_items = {r["employee_id"]: r for r in ledger.get_period_line_items("2026-12")}
    assert "MAIN_E6" in dec_items
    assert dec_items["MAIN_E6"]["compliant"] == 0
    w2_map = {w["employee_id"]: w for w in ledger.annual_w2_summary(2026)}
    assert Decimal(w2_map["MAIN_E6"]["w2_box_1_3_5_taxable"]) > Decimal("0.00")


def test_7_invoice_ceiling_cost_as_new_and_first_year_basis() -> None:
    """#7: Local invoice+sales tax ceiling, used-car cost-as-new, and first-year basis across years."""
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    std_lux = StandardAutomobile(
        id="lux_inv",
        year=2026,
        make="Lux",
        model="Sedan",
        vehicle_class="medium_sedan",
        msrp=Decimal("64000.00"),
        invoice_price=Decimal("58500.00"),
        fuel_type="gasoline",
        epa_combined_mpg=Decimal("26.0"),
    )
    prog_lux = FavrProgramConfig(
        program_name="Inv Ceiling", tax_year=2026, standard_vehicle_id="custom", custom_standard_auto=std_lux
    )
    emps, decls = _clean_fleet(5, state="CA")
    msum = {
        e.employee_id: EmployeeMileageSummary(
            employee_id=e.employee_id, total_submitted_trips=10, valid_trip_count=10, rejected_trip_count=0,
            substantiated_business_miles=Decimal("15000"), h1_substantiated_miles=Decimal("7500"),
            h2_substantiated_miles=Decimal("7500"), rejected_miles=Decimal("0"),
            required_min_miles=Decimal("12000"), meets_min_mileage=True, pacing_alert=False, odometer_consistent=True,
        )
        for e in emps
    }
    rep_inv = evaluate_program_compliance(prog_lux, emps, decls, msum, store)
    assert any(v.rule_id == "IRS-6.02-MAX-STD-COST" for v in rep_inv.violations)

    # Used car bought for $21,000 whose cost_as_new=$31,500 against $35,000 Year-2 std cost using $30,000 Year-1 basis
    prog_yr2 = FavrProgramConfig(
        program_name="Year2",
        tax_year=2026,
        standard_vehicle_id="custom",
        custom_standard_auto=StandardAutomobile(
            id="yr2", year=2026, make="Toyota", model="RAV4", vehicle_class="compact_suv",
            msrp=Decimal("35000.00"), fuel_type="gasoline", epa_combined_mpg=Decimal("30.0"),
        ),
    )
    decls_ok = [
        d.model_copy(
            update={
                "purchase_or_cap_cost": Decimal("21000.00"),
                "cost_as_new": Decimal("28000.00"),
                "first_allowance_year": 2024,
                "first_year_standard_auto_cost": Decimal("30000.00"),
            }
        )
        for d in decls
    ]
    assert evaluate_program_compliance(prog_yr2, emps, decls_ok, msum, store).plan_compliant is True


def test_8_w2_box_12_code_l_conditional_reporting(tmp_path: Path) -> None:
    """#8: Fully substantiated zero-excess drivers emit 0.00 in Box 12 Code L; excess drivers report Code L."""
    ledger = FavrLedger(tmp_path / "code_l.sqlite")
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    prog = FavrProgramConfig(
        program_name="Code L",
        tax_year=2026,
        standard_vehicle_id="toyota_rav4_le_2026",
        optional_high_mileage_rate=Decimal("0.10"),
        high_mileage_threshold=18000,
    )
    ledger.upsert_program("MAIN", prog)
    emps, decls = _clean_fleet(5)
    for e, d in zip(emps, decls):
        ledger.upsert_employee(e)
        ledger.record_declaration(f"D-{e.employee_id}", d)

    trips = []
    for m in range(1, 13):
        for idx, e in enumerate(emps, start=1):
            mi = Decimal("800") if idx == 1 else Decimal("625")
            for half, day_num in enumerate((10, 20), start=1):
                trips.append(
                    MileageTrip(
                        trip_id=f"T-{e.employee_id}-{m}-{half}",
                        employee_id=e.employee_id,
                        trip_date=date(2026, m, day_num),
                        submitted_date=date(2026, m, day_num + 1),
                        origin="HQ",
                        destination=f"Client {half}",
                        business_purpose=f"Customer QBR {half}",
                        miles=mi,
                    )
                )
    ledger.record_trips(trips)
    for m in range(1, 13):
        ledger.close_month("MAIN", f"2026-{m:02d}", store)

    rows = {r["employee_id"]: r for r in ledger.annual_w2_summary(2026)}
    assert Decimal(rows["MAIN_E1"]["w2_box_1_3_5_taxable"]) > Decimal("0.00")
    assert rows["MAIN_E1"]["w2_box_12_code_l_nontaxable"] == rows["MAIN_E1"]["annual_nontaxable_reimbursement"]
    assert Decimal(rows["MAIN_E2"]["w2_box_1_3_5_taxable"]) == Decimal("0.00")
    assert rows["MAIN_E2"]["w2_box_12_code_l_nontaxable"] == "0.00"
    assert Decimal(rows["MAIN_E2"]["annual_nontaxable_reimbursement"]) > Decimal("0.00")

    csv_p = export_w2_box12l_csv(list(rows.values()), 2026, tmp_path / "w2.csv")
    csv_rows = {r["employee_id"]: r for r in csv.DictReader(csv_p.open("r", encoding="utf-8"))}
    assert csv_rows["MAIN_E2"]["w2_box_12_code_l_nontaxable"] == "0.00"
    assert Decimal(csv_rows["MAIN_E2"]["annual_nontaxable_reimbursement"]) > Decimal("0.00")


def test_9_mileage_auditor_coverage_and_unknown_employee() -> None:
    """#9: Pre-hire, prior-year, post-cutoff, and unknown-employee trips are strictly rejected."""
    prog = FavrProgramConfig(program_name="Log Bounds", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    apr_emp = Employee(
        employee_id="E_APR", name="April Hire",
        residence=Locality(city="Dallas", state="TX"), driving_territory=Locality(city="Dallas", state="TX"),
        hire_date=date(2026, 4, 1),
    )
    trips = [
        MileageTrip(trip_id="PRE-HIRE", employee_id="E_APR", trip_date=date(2026, 3, 15), submitted_date=date(2026, 3, 16), origin="A", destination="B", business_purpose="Customer call", miles=Decimal("20")),
        MileageTrip(trip_id="POST-CUTOFF", employee_id="E_APR", trip_date=date(2026, 4, 10), submitted_date=date(2026, 4, 11), origin="A", destination="B", business_purpose="Customer call", miles=Decimal("25")),
        MileageTrip(trip_id="PRIOR-YR", employee_id="E_APR", trip_date=date(2025, 12, 20), submitted_date=date(2025, 12, 22), origin="A", destination="B", business_purpose="Customer call", miles=Decimal("30")),
        MileageTrip(trip_id="UNKNOWN", employee_id="UNK_99", trip_date=date(2026, 4, 5), submitted_date=date(2026, 4, 6), origin="A", destination="B", business_purpose="Customer call", miles=Decimal("40")),
    ]
    res = audit_mileage_logs(trips, [apr_emp], [], prog, as_of_date=date(2026, 4, 9))
    assert res.valid_trips == []
    assert len(res.rejected_trips) == 4
    assert res.by_employee["E_APR"].valid_trip_count == 0
    rule_ids = {i.rule_id for i in res.issues}
    assert {"IRS-6.05-OUTSIDE-EMPLOYMENT", "IRC-274D-AFTER-CUTOFF", "IRC-274D-OUTSIDE-TAX-YEAR", "ROSTER-UNKNOWN-EMP"} <= rule_ids


def test_10_and_11_dec_page_future_vin_and_portal_vehicle_attestation(tmp_path: Path) -> None:
    """#10 & #11: Future policy & VIN mismatch require review; portal stores real vehicle & declined attestation."""
    vin_declared = compute_vin_with_check_digit("1HGCV1F10LA000001")
    vin_other = compute_vin_with_check_digit("1FA6P8CF0H5300099")
    future_pdf = generate_sample_dec_page_pdf(
        None, "GEICO", "P-FUT", "Driver One", vin_declared, date(2027, 1, 1), date(2027, 12, 31)
    )
    ext_fut = parse_insurance_dec_page_pdf(
        future_pdf, as_of_date=date(2026, 12, 1), expected_vin=vin_declared
    )
    assert ext_fut.policy_active_as_of is False
    assert ext_fut.meets_program_limits is False
    assert ext_fut.needs_human_review is True

    wrong_vin_pdf = generate_sample_dec_page_pdf(
        None, "GEICO", "P-OTHER", "Driver One", vin_other, date(2026, 1, 1), date(2026, 12, 31)
    )
    ext_vin = parse_insurance_dec_page_pdf(
        wrong_vin_pdf, as_of_date=date(2026, 1, 15), expected_vin=vin_declared
    )
    assert ext_vin.vin_matches is False
    assert ext_vin.needs_human_review is True

    db_file = str(tmp_path / "p10_11.sqlite")
    svc = FavrPortalService(db_file)
    svc.auth.create_user("ADM", "adm@test.com", "admin")
    svc.auth.create_user("D1", "d1@test.com", "driver", employee_id="E1")
    adm_tok = f"Bearer {_admin_tok(svc)}"
    drv_tok = f"Bearer {_admin_tok(svc, 'd1@test.com')}"
    svc.setup_program_and_roster(
        adm_tok,
        "MAIN",
        FavrProgramConfig(program_name="Attest", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026"),
        [
            Employee(
                employee_id="E1", name="Driver One",
                residence=Locality(city="Dallas", state="TX"), driving_territory=Locality(city="Dallas", state="TX"),
                hire_date=date(2026, 1, 1),
            )
        ],
    )
    res = api_portal_driver_section_606(
        PortalSection606Request(
            program_id="MAIN",
            employee_id="E1",
            vin=vin_declared,
            make="Honda",
            model="Accord",
            model_year=2024,
            purchase_or_cap_cost=Decimal("29500.00"),
            odometer_reading=15000,
            dec_page_pdf_b64=base64.b64encode(wrong_vin_pdf).decode("ascii"),
            signer_name="Driver One",
            ownership_type="leased",
            no_prohibited_depreciation_attested=False,
            db_path=db_file,
        ),
        authorization=drv_tok,
    )
    assert res["limits_verified"] is False
    decls = svc.ledger.list_declarations("E1")
    assert decls[0].make == "Honda" and decls[0].model == "Accord" and decls[0].model_year == 2024
    assert decls[0].ownership_type == "leased"
    assert decls[0].no_prohibited_depreciation_attested is False
    assert decls[0].attestation_text.startswith("DECLINED:")
    assert len(svc.admin_list_review_queue(adm_tok)["pending_declarations"]) == 1


def test_26_and_34_durable_per_period_exports_and_607_schedule(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#26 & #34: Durable per-period PDFs survive multiple closes & container recovery; §6.07 details each month."""
    export_root = tmp_path / "durable_exports"
    monkeypatch.setenv("OPENFAVR_EXPORT_DIR", str(export_root))

    svc = FavrPortalService(tmp_path / "p26_34.sqlite")
    svc.auth.create_user("ADM", "adm@test.com", "admin")
    tok = _admin_tok(svc)
    prog = FavrProgramConfig(program_name="Durable", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    emps, decls = _clean_fleet(5)
    emps[0].hire_date = date(2026, 1, 16)  # Partial month in January (16/31 days)
    svc.setup_program_and_roster(tok, "MAIN", prog, emps)
    for d in decls:
        svc.ledger.record_declaration(f"D-{d.employee_id}", d)
    svc.ledger.record_event(
        "EV-MOVE-1",
        "MAIN_E1",
        date(2026, 2, 1),
        "locality_move",
        {
            "residence": {"city": "San Francisco", "state": "CA", "zip_code": "94107"},
            "driving_territory": {"city": "San Francisco", "state": "CA", "zip_code": "94107"},
        },
    )

    c1 = svc.admin_close_month_and_export(tok, "MAIN", "2026-01")
    c2 = svc.admin_close_month_and_export(tok, "MAIN", "2026-02")
    p1 = Path(c1["exports"]["plan_pdf"])
    p2 = Path(c2["exports"]["plan_pdf"])
    g1 = Path(c1["exports"]["gusto_csv"])
    assert p1.name == "plan_document_2026-01.pdf"
    assert p2.name == "plan_document_2026-02.pdf"
    assert p1.exists() and p2.exists()
    gusto_sha1 = hashlib.sha256(g1.read_bytes()).hexdigest()
    plan_sha2 = hashlib.sha256(p2.read_bytes()).hexdigest()

    # Simulate container replacement wiping exported files, then restartable retry restores without re-posting
    p1.unlink()
    g1.unlink()
    rebuilt = svc.admin_close_month_and_export(tok, "MAIN", "2026-01")
    assert rebuilt.get("resumed_exports") is True
    assert p1.exists() and g1.exists()
    assert hashlib.sha256(g1.read_bytes()).hexdigest() == gusto_sha1
    assert hashlib.sha256(p2.read_bytes()).hexdigest() == plan_sha2
    art_p1 = svc.ledger.get_export_artifact("ART-2026-01-plan")
    assert art_p1["sha256"] == hashlib.sha256(p1.read_bytes()).hexdigest()

    # Complete year through Dec so §6.07 annual statement includes Jan partial + Feb move + MACRS disclosure
    trips = [
        MileageTrip(
            trip_id=f"T-{e.employee_id}-{m}-{half}", employee_id=e.employee_id,
            trip_date=date(2026, m, day_num), submitted_date=date(2026, m, day_num + 1),
            origin="HQ", destination=f"Client {half}", business_purpose=f"Territory visit {half}", miles=Decimal("625"),
        )
        for m in range(1, 13)
        for e in emps
        for half, day_num in ((1, 18), (2, 24))
    ]
    svc.ledger.record_trips(trips)
    for m in range(3, 13):
        svc.admin_close_month_and_export(tok, "MAIN", f"2026-{m:02d}")

    w2_e1 = [r for r in svc.ledger.annual_w2_summary(2026) if r["employee_id"] == "MAIN_E1"][0]
    assert len(w2_e1["period_depreciation_schedule"]) == 12
    assert w2_e1["period_depreciation_schedule"][0]["active_days"] == 16
    pdf_607 = render_section_607_pdf(prog, w2_e1, tmp_path / "sec607_e1.pdf")
    doc = pymupdf.open(str(pdf_607))
    txt = "\n".join(page.get_text("text") for page in doc)
    doc.close()
    assert "2026-01: active_days=16/31" in txt
    assert "2026-02: active_days=28/28" in txt
    assert "168(f)(1)" in txt

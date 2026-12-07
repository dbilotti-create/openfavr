"""Outside Judge 1: IRS Rev. Proc. 2019-46 §6 statutory unit tests & 10,000-roster fuzzer."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from openfavr.calculator import calculate_driver_rate
from openfavr.compliance import evaluate_program_compliance
from openfavr.data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotStore
from openfavr.judges import run_statutory_fuzzer_judge
from openfavr.mileage_validator import audit_mileage_logs
from openfavr.models import (
    Employee,
    EmployeeMileageSummary,
    FavrProgramConfig,
    Locality,
    MileageTrip,
    StandardAutomobile,
    VehicleDeclaration,
)


def _base_roster(count: int = 5) -> tuple[list[Employee], list[VehicleDeclaration], dict[str, EmployeeMileageSummary]]:
    emps = []
    decls = []
    msum = {}
    for i in range(count):
        eid = f"E{i+1:02d}"
        emps.append(
            Employee(
                employee_id=eid,
                name=f"Employee {i+1}",
                residence=Locality(city="Dallas", state="TX"),
                driving_territory=Locality(city="Dallas", state="TX"),
                hire_date=date(2025, 1, 1),
            )
        )
        decls.append(
            VehicleDeclaration(
                employee_id=eid,
                declaration_type="annual",
                submitted_date=date(2026, 1, 15),
                coverage_start_date=date(2026, 1, 1),
                make="Toyota",
                model="RAV4",
                model_year=2025,
                purchase_or_cap_cost=Decimal("31500.00"),
                insurance_limits_verified=True,
                odometer_reading=15000,
                no_prohibited_depreciation_attested=True,
            )
        )
        msum[eid] = EmployeeMileageSummary(
            employee_id=eid,
            total_submitted_trips=20,
            valid_trip_count=20,
            rejected_trip_count=0,
            substantiated_business_miles=Decimal("15000.00"),
            h1_substantiated_miles=Decimal("7500.00"),
            h2_substantiated_miles=Decimal("7500.00"),
            rejected_miles=Decimal("0.00"),
            required_min_miles=Decimal("12000.00"),
            meets_min_mileage=True,
            pacing_alert=False,
            odometer_consistent=True,
        )
    return emps, decls, msum


def test_statutory_disqualifiers() -> None:
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    prog = FavrProgramConfig(program_name="Unit Test Plan", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")

    # 1. Baseline 5-driver roster passes
    emps, decls, msum = _base_roster(5)
    assert evaluate_program_compliance(prog, emps, decls, msum, store).plan_compliant is True

    # 2. Non-overlapping 3 + 3 employees != 5 simultaneous employees
    emps_split, decls_split, msum_split = _base_roster(6)
    for e in emps_split[:3]:
        e.hire_date = date(2026, 1, 1)
        e.termination_date = date(2026, 6, 30)
    for e in emps_split[3:]:
        e.hire_date = date(2026, 7, 1)
        e.termination_date = date(2026, 12, 31)
    for d in decls_split:
        d.declaration_type = "initial"
        d.coverage_start_date = date(2026, 1, 1) if d.employee_id in {"E01", "E02", "E03"} else date(2026, 7, 1)
        d.submitted_date = d.coverage_start_date + timedelta(days=5)
    res_split = evaluate_program_compliance(prog, emps_split, decls_split, msum_split, store)
    assert res_split.plan_compliant is False
    assert any(v.rule_id == "IRS-6.01-MIN-EMPLOYEES" for v in res_split.violations)

    # 3. Standard auto > $61,700 fails IRS-6.02-MAX-STD-COST
    prog_exp = FavrProgramConfig(
        program_name="Luxury",
        tax_year=2026,
        standard_vehicle_id="custom",
        custom_standard_auto=StandardAutomobile(
            id="lux", year=2026, make="Lux", model="SUV", vehicle_class="midsize_suv",
            msrp=Decimal("64000.00"), fuel_type="gasoline", epa_combined_mpg=Decimal("22.0")
        ),
    )
    res_exp = evaluate_program_compliance(prog_exp, emps, decls, msum, store)
    assert res_exp.plan_compliant is False
    assert any(v.rule_id == "IRS-6.02-MAX-STD-COST" for v in res_exp.violations)

    # 4. Control employee disqualified + majority management disqualified
    emps_mgmt, decls_mgmt, msum_mgmt = _base_roster(6)
    emps_mgmt[0].is_control_employee = True
    for e in emps_mgmt[1:4]:
        e.is_management = True
    res_mgmt = evaluate_program_compliance(prog, emps_mgmt, decls_mgmt, msum_mgmt, store)
    assert res_mgmt.plan_compliant is False
    assert "E01" in res_mgmt.disqualified_employee_ids
    assert any(v.rule_id == "IRS-6.05-MAJORITY-MANAGEMENT" for v in res_mgmt.violations)

    # 5. Business use percentage capped at 75%
    emps[0].projected_annual_business_miles = 19000
    emps[0].projected_total_annual_miles = 20000
    rate = calculate_driver_rate(prog, emps[0], store)
    assert rate.breakdown.raw_business_use_pct == Decimal("0.9500")
    assert rate.breakdown.effective_business_use_pct == Decimal("0.75")
    assert rate.breakdown.business_use_capped is True

    # 6. Late §6.06 declaration (>30 days) disqualifies participant
    decls[0].submitted_date = date(2026, 2, 10)
    res_late = evaluate_program_compliance(prog, emps, decls, msum, store)
    assert res_late.plan_compliant is False
    assert "E01" in res_late.disqualified_employee_ids


def test_irc_274d_mileage_and_odometer_checks() -> None:
    prog = FavrProgramConfig(program_name="Logs", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    emps, _, _ = _base_roster(1)
    decls = [
        VehicleDeclaration(
            employee_id="E01", declaration_type="annual", submitted_date=date(2026, 1, 5),
            coverage_start_date=date(2026, 1, 1), make="Toyota", model="RAV4", model_year=2025,
            purchase_or_cap_cost=Decimal("31500.00"), insurance_limits_verified=True,
            odometer_reading=10000, no_prohibited_depreciation_attested=True,
        ),
        VehicleDeclaration(
            employee_id="E01", declaration_type="annual", submitted_date=date(2026, 12, 20),
            coverage_start_date=date(2026, 1, 1), make="Toyota", model="RAV4", model_year=2025,
            purchase_or_cap_cost=Decimal("31500.00"), insurance_limits_verified=True,
            odometer_reading=12000, no_prohibited_depreciation_attested=True,
        ),
    ]
    trips = [
        MileageTrip(trip_id="T1A", employee_id="E01", trip_date=date(2026, 3, 1), submitted_date=date(2026, 3, 5), origin="HQ", destination="Client A", business_purpose="Sales demo", miles=Decimal("850")),
        MileageTrip(trip_id="T1B", employee_id="E01", trip_date=date(2026, 3, 10), submitted_date=date(2026, 3, 12), origin="HQ", destination="Client A2", business_purpose="Sales demo 2", miles=Decimal("850")),
        MileageTrip(trip_id="T1C", employee_id="E01", trip_date=date(2026, 3, 20), submitted_date=date(2026, 3, 22), origin="HQ", destination="Client A3", business_purpose="Sales demo 3", miles=Decimal("850")),
        MileageTrip(trip_id="T2", employee_id="E01", trip_date=date(2026, 4, 1), submitted_date=date(2026, 7, 15), origin="HQ", destination="Client B", business_purpose="Quarterly review", miles=Decimal("50")),
        MileageTrip(trip_id="T3", employee_id="E01", trip_date=date(2026, 5, 1), submitted_date=date(2026, 5, 2), origin="HQ", destination="Client C", business_purpose="business", miles=Decimal("40")),
    ]
    res = audit_mileage_logs(trips, emps, decls, prog)
    assert len(res.valid_trips) == 3
    assert len(res.rejected_trips) == 2
    assert res.by_employee["E01"].odometer_consistent is False  # 2550 claimed > 2000 odo delta


def test_judge_1_ten_thousand_rosters_fuzzer() -> None:
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    report = run_statutory_fuzzer_judge(store, trials=10000, seed=20260405)
    print(f"\n[Judge 1 Statutory Fuzzer] {report}")
    assert report["false_tax_free_classifications"] == 0
    assert report["oracle_mismatches"] == 0
    assert report["passed"] is True

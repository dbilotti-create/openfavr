"""Reusable three-judge evaluation suite (Statutory Fuzzer, AAA Benchmark, Audit Replay)."""

from __future__ import annotations

import random
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from .calculator import calculate_fleet_rates, calculate_national_benchmark_rate, compute_coverage_proration
from .compliance import evaluate_program_compliance, reconcile_annual_payroll
from .data_loader import SnapshotStore
from .mileage_validator import audit_mileage_logs
from .models import (
    Employee,
    EmployeeMileageSummary,
    FavrProgramConfig,
    Locality,
    MileageTrip,
    VehicleDeclaration,
    q_cent,
)
from .state_indemnification import simulate_state_indemnification


METROS_10 = [
    ("San Francisco", "CA"),
    ("Los Angeles", "CA"),
    ("New York", "NY"),
    ("Miami", "FL"),
    ("Chicago", "IL"),
    ("Dallas", "TX"),
    ("Denver", "CO"),
    ("Seattle", "WA"),
    ("Phoenix", "AZ"),
    ("Des Moines", "IA"),
]


def oracle_plan_compliant(
    program: FavrProgramConfig,
    employees: list[Employee],
    declarations: list[VehicleDeclaration],
    mileage_summary: dict[str, EmployeeMileageSummary],
    store: SnapshotStore,
) -> bool:
    """Independent statutory oracle implementing IRS Rev. Proc. 2019-46 §6."""
    rules = store.irs_params["statutory_rules"]
    std_cost = q_cent(store.get_vehicle(program.standard_vehicle_id).msrp)
    if std_cost > store.get_max_standard_auto_cost(program.tax_year):
        return False
    if program.retention_years < 2:
        return False
    if program.payment_cadence not in rules["valid_payment_cadences"]:
        return False

    qualifying: list[Employee] = []
    min_cost = q_cent(std_cost * Decimal("0.90"))
    for emp in employees:
        if emp.is_control_employee:
            continue
        emp_decls = [d for d in declarations if d.employee_id == emp.employee_id]
        if not emp_decls:
            continue
        # Timing check
        timing_ok = True
        if emp.hire_date < date(program.tax_year, 1, 1):
            ann = [d for d in emp_decls if d.declaration_type == "annual" and d.coverage_start_date.year == program.tax_year]
            ini = [d for d in emp_decls if d.declaration_type == "initial" and d.coverage_start_date.year == program.tax_year]
            if ann:
                if (ann[0].submitted_date - date(program.tax_year, 1, 1)).days > 30:
                    timing_ok = False
            elif ini:
                if (ini[0].submitted_date - ini[0].coverage_start_date).days > 30:
                    timing_ok = False
            else:
                timing_ok = False
        else:
            ini = [d for d in emp_decls if d.declaration_type == "initial"]
            if not ini:
                timing_ok = False
            else:
                delta = (ini[0].submitted_date - ini[0].coverage_start_date).days
                if delta > 30 or delta < -30:
                    timing_ok = False
        if not timing_ok:
            continue

        decls_ok = all(
            (program.tax_year - d.model_year) <= program.retention_years
            and d.purchase_or_cap_cost >= min_cost
            and d.insurance_limits_verified
            and d.no_prohibited_depreciation_attested
            for d in emp_decls
        )
        if not decls_ok:
            continue

        _, _, proration = compute_coverage_proration(emp, program.tax_year)
        req_miles = q_cent(
            max(Decimal("5000"), Decimal("0.80") * Decimal(program.projected_annual_business_miles))
            * proration
        )
        msum = mileage_summary.get(emp.employee_id)
        if not msum or msum.substantiated_business_miles < req_miles or not msum.odometer_consistent:
            continue
        qualifying.append(emp)

    if len(qualifying) < 5:
        return False

    # Check simultaneous coverage and management majority at every effective-dated boundary (incl. 1-day gaps)
    year_start = date(program.tax_year, 1, 1)
    year_end = date(program.tax_year, 12, 31)
    intervals = [
        (e, max(year_start, e.hire_date), min(year_end, e.termination_date or year_end))
        for e in qualifying
    ]
    dates_to_check: set[date] = {year_start, year_end}
    for _, s, e in intervals:
        dates_to_check.add(s)
        dates_to_check.add(e)
        if s > year_start:
            dates_to_check.add(s - timedelta(days=1))
        if e < year_end:
            dates_to_check.add(e + timedelta(days=1))
    if any(sum(1 for _, s, e in intervals if s <= d <= e) < 5 for d in dates_to_check):
        return False

    for d in dates_to_check:
        active = [emp for emp, s, e in intervals if s <= d <= e]
        if active and sum(1 for emp in active if emp.is_management) * 2 > len(active):
            return False
    return True


def run_statutory_fuzzer_judge(
    store: SnapshotStore, trials: int = 10000, seed: int = 20260405
) -> dict[str, Any]:
    """Judge 1: Fuzz 10,000 adversarial rosters against the independent statutory oracle."""
    rng = random.Random(seed)
    false_positives = 0
    mismatches = 0
    compliant_count = 0

    vehicle_ids = list(store.vehicles.keys())
    for i in range(trials):
        vid = rng.choice(vehicle_ids)
        std_cost = store.get_vehicle(vid).msrp
        structured_clean = (i % 10) < 3  # 30% start near-compliant, 70% wild random rosters
        ret_years = rng.choice([2, 3, 4]) if structured_clean else rng.choice([1, 2, 3, 4, 4, 4])
        cadence = rng.choice(["monthly", "quarterly"])
        prog = FavrProgramConfig(
            program_name=f"Fuzz-{i}",
            tax_year=2026,
            standard_vehicle_id=vid,
            retention_years=ret_years,
            payment_cadence=cadence,
        )
        n_emp = rng.randint(5, 9) if structured_clean else rng.randint(3, 12)
        emps: list[Employee] = []
        decls: list[VehicleDeclaration] = []
        msum: dict[str, EmployeeMileageSummary] = {}

        for j in range(n_emp):
            eid = f"E{j:02d}"
            city, st = rng.choice(METROS_10)
            if structured_clean:
                hire = date(2025, 1, 1) if rng.random() < 0.85 else date(2026, rng.randint(2, 8), 1)
                term = None if rng.random() < 0.92 else date(2026, rng.randint(9, 12), 28)
                is_ctrl = rng.random() < 0.03
                is_mgmt = rng.random() < 0.25
            else:
                hire = date(2025, 1, 1) if rng.random() < 0.7 else date(2026, rng.randint(1, 9), 1)
                term = None if rng.random() < 0.85 else date(2026, rng.randint(6, 12), 28)
                is_ctrl = rng.random() < 0.10
                is_mgmt = rng.random() < 0.35
            if term and term < hire:
                term = None
            emp = Employee(
                employee_id=eid,
                name=f"Driver {j}",
                residence=Locality(city=city, state=st),
                driving_territory=Locality(city=city, state=st),
                hire_date=hire,
                termination_date=term,
                is_control_employee=is_ctrl,
                is_management=is_mgmt,
            )
            emps.append(emp)

            cov_start = date(2026, 1, 1) if hire < date(2026, 1, 1) else hire
            dtype = "annual" if hire < date(2026, 1, 1) else "initial"
            if structured_clean:
                lag = rng.choice([5, 12, 25, 35])
                cost_mult = Decimal(str(rng.choice([0.88, 0.92, 1.00, 1.08])))
                myear = rng.choice([2024, 2025, 2026])
                include_decl = rng.random() > 0.02
                ins_ok = rng.random() > 0.03
                att_ok = rng.random() > 0.02
                sub_miles = Decimal(str(rng.choice([4500, 12500, 14000, 16000])))
                odo_ok = rng.random() > 0.01
            else:
                lag = rng.choice([5, 10, 20, 29, 35])
                cost_mult = Decimal(str(rng.choice([0.85, 0.90, 0.95, 1.05, 1.15])))
                myear = rng.choice([2020, 2022, 2024, 2025, 2026])
                include_decl = rng.random() > 0.04
                ins_ok = rng.random() > 0.08
                att_ok = rng.random() > 0.05
                sub_miles = Decimal(str(rng.choice([3200, 4800, 5200, 12500, 16000])))
                odo_ok = rng.random() > 0.03

            if include_decl:
                decls.append(
                    VehicleDeclaration(
                        employee_id=eid,
                        declaration_type=dtype,
                        submitted_date=cov_start + timedelta(days=lag),
                        coverage_start_date=cov_start,
                        make="Test",
                        model="Car",
                        model_year=myear,
                        purchase_or_cap_cost=q_cent(std_cost * cost_mult),
                        insurance_limits_verified=ins_ok,
                        odometer_reading=10000,
                        no_prohibited_depreciation_attested=att_ok,
                    )
                )

            msum[eid] = EmployeeMileageSummary(
                employee_id=eid,
                total_submitted_trips=10,
                valid_trip_count=10,
                rejected_trip_count=0,
                substantiated_business_miles=sub_miles,
                h1_substantiated_miles=sub_miles / 2,
                h2_substantiated_miles=sub_miles / 2,
                rejected_miles=Decimal("0.00"),
                required_min_miles=Decimal("12000"),
                meets_min_mileage=sub_miles >= Decimal("12000"),
                pacing_alert=False,
                odometer_consistent=odo_ok,
            )

        engine_res = evaluate_program_compliance(prog, emps, decls, msum, store)
        oracle_ok = oracle_plan_compliant(prog, emps, decls, msum, store)
        if engine_res.plan_compliant:
            compliant_count += 1
        if engine_res.plan_compliant and not oracle_ok:
            false_positives += 1
        if engine_res.plan_compliant != oracle_ok:
            mismatches += 1

    return {
        "trials": trials,
        "compliant_plans": compliant_count,
        "false_tax_free_classifications": false_positives,
        "oracle_mismatches": mismatches,
        "passed": false_positives == 0 and mismatches == 0,
    }


def run_benchmark_judge(store: SnapshotStore) -> dict[str, Any]:
    """Judge 2: Benchmark 10 vehicles x 10 metros and compare national averages vs AAA Your Driving Costs."""
    aaa = store.aaa_benchmarks["classes"]
    class_results: dict[str, dict[str, Any]] = {}
    all_within_8pct = True

    for cls_name, bench in aaa.items():
        vid = bench["representative_vehicle_id"]
        prog = FavrProgramConfig(
            program_name=f"AAA-Bench-{cls_name}",
            tax_year=2026,
            standard_vehicle_id=vid,
            retention_years=4,
        )
        nat = calculate_national_benchmark_rate(prog, store)
        aaa_favr_cpm = Decimal(str(bench["favr_eligible_per_mile"]))
        aaa_raw_cpm = Decimal(str(bench["raw_total_per_mile"]))
        delta_pct = ((nat.full_cost_per_mile_at_15k - aaa_favr_cpm) / aaa_favr_cpm) * Decimal("100")
        within = abs(delta_pct) <= Decimal("8.0")
        if not within:
            all_within_8pct = False

        class_results[cls_name] = {
            "vehicle_id": vid,
            "openfavr_favr_eligible_cpm": str(nat.full_cost_per_mile_at_15k),
            "aaa_favr_eligible_cpm": str(aaa_favr_cpm),
            "aaa_raw_total_incl_finance_cpm": str(aaa_raw_cpm),
            "variance_vs_aaa_favr_pct": f"{delta_pct:+.2f}%",
            "within_8pct": within,
            "components": {
                "openfavr_depreciation": str(nat.annual_depreciation),
                "aaa_depreciation": str(bench["components"]["depreciation_annual"]),
                "openfavr_insurance": str(nat.annual_insurance),
                "aaa_insurance": str(bench["components"]["insurance_annual"]),
                "openfavr_fuel_cpm": str(nat.fuel_per_mile),
                "aaa_fuel_cpm": str(bench["components"]["fuel_per_mile"]),
                "openfavr_maint_cpm": str(nat.maintenance_tires_per_mile),
                "aaa_maint_cpm": str(bench["components"]["maintenance_per_mile"]),
            },
        }

    # Also compute 10 vehicles x 10 metros matrix to verify 100 localized calculations
    vehicles = store.list_vehicles()[:10]
    matrix_count = 0
    for v in vehicles:
        prog = FavrProgramConfig(program_name=f"Matrix-{v.id}", tax_year=2026, standard_vehicle_id=v.id)
        emps = [
            Employee(
                employee_id=f"M{idx}",
                name=f"Driver {city}",
                residence=Locality(city=city, state=st),
                driving_territory=Locality(city=city, state=st),
                hire_date=date(2026, 1, 1),
            )
            for idx, (city, st) in enumerate(METROS_10)
        ]
        rates = calculate_fleet_rates(prog, emps, store)
        matrix_count += len(rates)

    return {
        "matrix_pairs_computed": matrix_count,
        "classes": class_results,
        "passed": all_within_8pct and matrix_count == 100,
    }


def run_audit_replay_judge(store: SnapshotStore) -> dict[str, Any]:
    """Judge 3: 12-month synthetic fleet replay with 6 mid-year regulatory & cost shocks."""
    prog = FavrProgramConfig(
        program_name="Audit Replay 2026",
        tax_year=2026,
        standard_vehicle_id="toyota_rav4_le_2026",
        retention_years=4,
        projected_annual_business_miles=15000,
        projected_total_annual_miles=20000,
        optional_high_mileage_rate=Decimal("0.15"),
        high_mileage_threshold=18000,
    )
    employees = [
        Employee(employee_id="R01", name="CA Driver", residence=Locality(city="San Francisco", state="CA"), driving_territory=Locality(city="San Francisco", state="CA"), hire_date=date(2025, 1, 1)),
        Employee(employee_id="R02", name="TX Low Miles", residence=Locality(city="Dallas", state="TX"), driving_territory=Locality(city="Dallas", state="TX"), hire_date=date(2025, 1, 1)),
        Employee(employee_id="R03", name="IL Midyear Hire", residence=Locality(city="Chicago", state="IL"), driving_territory=Locality(city="Chicago", state="IL"), hire_date=date(2026, 7, 1)),
        Employee(employee_id="R04", name="NY Sub90 Replacement", residence=Locality(city="New York", state="NY"), driving_territory=Locality(city="New York", state="NY"), hire_date=date(2025, 1, 1)),
        Employee(employee_id="R05", name="FL Bad Logs", residence=Locality(city="Miami", state="FL"), driving_territory=Locality(city="Miami", state="FL"), hire_date=date(2025, 1, 1)),
        Employee(employee_id="R06", name="CO High Mileage", residence=Locality(city="Denver", state="CO"), driving_territory=Locality(city="Denver", state="CO"), hire_date=date(2025, 1, 1)),
        Employee(employee_id="R07", name="WA Clean Driver", residence=Locality(city="Seattle", state="WA"), driving_territory=Locality(city="Seattle", state="WA"), hire_date=date(2025, 1, 1)),
        Employee(employee_id="R08", name="AZ Clean Driver", residence=Locality(city="Phoenix", state="AZ"), driving_territory=Locality(city="Phoenix", state="AZ"), hire_date=date(2025, 1, 1)),
        Employee(employee_id="R09", name="IA Clean Driver", residence=Locality(city="Des Moines", state="IA"), driving_territory=Locality(city="Des Moines", state="IA"), hire_date=date(2025, 1, 1)),
    ]

    std_msrp = store.get_vehicle(prog.standard_vehicle_id).msrp
    decls = [
        VehicleDeclaration(employee_id="R01", declaration_type="annual", submitted_date=date(2026, 1, 10), coverage_start_date=date(2026, 1, 1), make="Toyota", model="RAV4", model_year=2025, purchase_or_cap_cost=std_msrp, insurance_limits_verified=True, odometer_reading=10000, no_prohibited_depreciation_attested=True),
        VehicleDeclaration(employee_id="R02", declaration_type="annual", submitted_date=date(2026, 1, 10), coverage_start_date=date(2026, 1, 1), make="Toyota", model="RAV4", model_year=2025, purchase_or_cap_cost=std_msrp, insurance_limits_verified=True, odometer_reading=10000, no_prohibited_depreciation_attested=True),
        VehicleDeclaration(employee_id="R03", declaration_type="initial", submitted_date=date(2026, 7, 15), coverage_start_date=date(2026, 7, 1), make="Toyota", model="RAV4", model_year=2025, purchase_or_cap_cost=std_msrp, insurance_limits_verified=True, odometer_reading=5000, no_prohibited_depreciation_attested=True),
        # R04 buys a replacement car at 82% of standard auto cost (<90%)
        VehicleDeclaration(employee_id="R04", declaration_type="annual", submitted_date=date(2026, 1, 10), coverage_start_date=date(2026, 1, 1), make="Nissan", model="Versa", model_year=2025, purchase_or_cap_cost=q_cent(std_msrp * Decimal("0.82")), insurance_limits_verified=True, odometer_reading=12000, no_prohibited_depreciation_attested=True),
        VehicleDeclaration(employee_id="R05", declaration_type="annual", submitted_date=date(2026, 1, 10), coverage_start_date=date(2026, 1, 1), make="Toyota", model="RAV4", model_year=2025, purchase_or_cap_cost=std_msrp, insurance_limits_verified=True, odometer_reading=10000, no_prohibited_depreciation_attested=True),
        VehicleDeclaration(employee_id="R06", declaration_type="annual", submitted_date=date(2026, 1, 10), coverage_start_date=date(2026, 1, 1), make="Toyota", model="RAV4", model_year=2025, purchase_or_cap_cost=std_msrp, insurance_limits_verified=True, odometer_reading=10000, no_prohibited_depreciation_attested=True),
        VehicleDeclaration(employee_id="R07", declaration_type="annual", submitted_date=date(2026, 1, 10), coverage_start_date=date(2026, 1, 1), make="Toyota", model="RAV4", model_year=2025, purchase_or_cap_cost=std_msrp, insurance_limits_verified=True, odometer_reading=10000, no_prohibited_depreciation_attested=True),
        VehicleDeclaration(employee_id="R08", declaration_type="annual", submitted_date=date(2026, 1, 10), coverage_start_date=date(2026, 1, 1), make="Toyota", model="RAV4", model_year=2025, purchase_or_cap_cost=std_msrp, insurance_limits_verified=True, odometer_reading=10000, no_prohibited_depreciation_attested=True),
        VehicleDeclaration(employee_id="R09", declaration_type="annual", submitted_date=date(2026, 1, 10), coverage_start_date=date(2026, 1, 1), make="Toyota", model="RAV4", model_year=2025, purchase_or_cap_cost=std_msrp, insurance_limits_verified=True, odometer_reading=10000, no_prohibited_depreciation_attested=True),
    ]

    def make_split_trips(eid: str, h1_miles: int, h2_miles: int) -> list[MileageTrip]:
        out: list[MileageTrip] = []
        if h1_miles > 0:
            per = Decimal(h1_miles) / Decimal("10")
            for k in range(10):
                d = date(2026, 1, 15) + timedelta(days=k * 14)
                out.append(MileageTrip(trip_id=f"{eid}-H1-{k}", employee_id=eid, trip_date=d, submitted_date=d + timedelta(days=3), origin="Office", destination=f"Client {k}", business_purpose="Territory account visit", miles=per))
        if h2_miles > 0:
            per = Decimal(h2_miles) / Decimal("10")
            for k in range(10):
                d = date(2026, 7, 10) + timedelta(days=k * 14)
                out.append(MileageTrip(trip_id=f"{eid}-H2-{k}", employee_id=eid, trip_date=d, submitted_date=d + timedelta(days=3), origin="Office", destination=f"Client H2 {k}", business_purpose="Territory account visit", miles=per))
        return out

    trips: list[MileageTrip] = []
    trips += make_split_trips("R01", 7000, 7000)  # 14,000 mi CA
    trips += make_split_trips("R02", 2200, 2200)  # 4,400 mi TX (below 12,000 floor)
    trips += make_split_trips("R03", 0, 7000)     # 7,000 mi IL midyear (above prorated ~6,049 mi)
    trips += make_split_trips("R04", 7000, 7000)  # 14,000 mi NY (sub-90% car)
    # R05 FL: 12,500 valid + 1,000 rejected (late >60d & blank purpose) -> still >= 12,000 valid!
    trips += make_split_trips("R05", 6250, 6250)
    trips.append(MileageTrip(trip_id="R05-LATE", employee_id="R05", trip_date=date(2026, 2, 1), submitted_date=date(2026, 5, 1), origin="Miami", destination="Tampa", business_purpose="Client audit", miles=Decimal("500")))
    trips.append(MileageTrip(trip_id="R05-VAGUE", employee_id="R05", trip_date=date(2026, 9, 1), submitted_date=date(2026, 9, 5), origin="Miami", destination="Naples", business_purpose="business", miles=Decimal("500")))
    trips += make_split_trips("R06", 10000, 10000)  # 20,000 mi CO (2,000 high-mileage miles @ $0.15 = $300 taxable)
    trips += make_split_trips("R07", 7500, 7500)
    trips += make_split_trips("R08", 7500, 7500)
    trips += make_split_trips("R09", 7500, 7500)

    rates = calculate_fleet_rates(prog, employees, store)
    m_audit = audit_mileage_logs(trips, employees, decls, prog)
    comp = evaluate_program_compliance(prog, employees, decls, m_audit.by_employee, store)
    recs = reconcile_annual_payroll(prog, employees, rates, comp, m_audit.valid_trips, store)
    indem = simulate_state_indemnification(prog, employees, rates, store)

    rec_map = {r.employee_id: r for r in recs}
    r02 = rec_map["R02"]
    r04 = rec_map["R04"]
    r06 = rec_map["R06"]

    penny_invariant_ok = all(
        (r.tax_free_reimbursement + r.taxable_high_mileage_wages + r.taxable_noncompliant_excess) == r.total_favr_paid
        for r in recs
    )
    checks_ok = (
        comp.plan_compliant is True
        and comp.qualifying_covered_count == 7
        and comp.employee_status["R01"] is True
        and comp.employee_status["R02"] is False
        and comp.employee_status["R03"] is True
        and comp.employee_status["R04"] is False
        and comp.employee_status["R05"] is True
        and comp.employee_status["R06"] is True
        and m_audit.by_employee["R05"].rejected_trip_count == 2
        and r06.taxable_high_mileage_wages == Decimal("300.00")
        and r02.taxable_noncompliant_excess > Decimal("0.00")
        and r04.taxable_noncompliant_excess >= Decimal("0.00")
        and indem.total_recommended_true_up_reserve > Decimal("0.00")
        and penny_invariant_ok
    )

    return {
        "plan_compliant": comp.plan_compliant,
        "qualifying_count": comp.qualifying_covered_count,
        "r02_taxable_excess": str(r02.taxable_noncompliant_excess),
        "r06_taxable_high_mileage": str(r06.taxable_high_mileage_wages),
        "r05_rejected_trips": m_audit.by_employee["R05"].rejected_trip_count,
        "strict_state_reserve": str(indem.total_recommended_true_up_reserve),
        "penny_invariant_ok": penny_invariant_ok,
        "passed": checks_ok,
    }

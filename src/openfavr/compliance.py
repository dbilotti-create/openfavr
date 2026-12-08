"""IRS Rev. Proc. 2019-46 §6 statutory compliance engine and payroll reclassification."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from .calculator import compute_coverage_proration, resolve_standard_auto
from .data_loader import SnapshotStore
from .models import (
    ComplianceReport,
    ComplianceViolation,
    DriverRate,
    Employee,
    EmployeeMileageSummary,
    FavrProgramConfig,
    MileageTrip,
    PeriodReconciliation,
    VehicleDeclaration,
    q_cent,
)


EMPLOYER_FICA_RATE = Decimal("0.0765")


def _transition_dates(intervals: list[tuple[date, date]], year_start: date, year_end: date) -> list[date]:
    sample_dates: set[date] = {year_start, year_end}
    for s, e in intervals:
        sample_dates.add(s)
        sample_dates.add(e)
        if s > year_start:
            sample_dates.add(s - timedelta(days=1))
        if e < year_end:
            sample_dates.add(e + timedelta(days=1))
    return sorted(sample_dates)


def _min_simultaneous_count(employees: list[Employee], tax_year: int) -> int:
    """Compute minimum simultaneous active headcount across effective-dated changes in tax_year."""
    year_start = date(tax_year, 1, 1)
    year_end = date(tax_year, 12, 31)
    intervals: list[tuple[date, date]] = []
    for emp in employees:
        start = max(year_start, emp.hire_date)
        end = min(year_end, emp.termination_date) if emp.termination_date else year_end
        if start <= end:
            intervals.append((start, end))
    if not intervals:
        return 0

    counts = [
        sum(1 for s, e in intervals if s <= d <= e)
        for d in _transition_dates(intervals, year_start, year_end)
    ]
    return min(counts) if counts else 0


def _evaluate_management_majority_over_time(
    employees: list[Employee], tax_year: int
) -> tuple[bool, bool, int, int]:
    """Check whether management > 50% or == 50% on any active effective date in tax_year."""
    year_start = date(tax_year, 1, 1)
    year_end = date(tax_year, 12, 31)
    intervals: list[tuple[Employee, date, date]] = []
    for emp in employees:
        start = max(year_start, emp.hire_date)
        end = min(year_end, emp.termination_date) if emp.termination_date else year_end
        if start <= end:
            intervals.append((emp, start, end))
    if not intervals:
        return False, False, 0, 0

    breach_pair: tuple[int, int] | None = None
    tie_pair: tuple[int, int] | None = None
    for d in _transition_dates([(s, e) for _, s, e in intervals], year_start, year_end):
        active = [emp for emp, s, e in intervals if s <= d <= e]
        if not active:
            continue
        mgmt = sum(1 for emp in active if emp.is_management)
        tot = len(active)
        if mgmt * 2 > tot and (breach_pair is None or mgmt > breach_pair[0]):
            breach_pair = (mgmt, tot)
        elif mgmt * 2 == tot and tie_pair is None:
            tie_pair = (mgmt, tot)

    if breach_pair is not None:
        return True, False, breach_pair[0], breach_pair[1]
    if tie_pair is not None:
        return False, True, tie_pair[0], tie_pair[1]
    mgmt_all = sum(1 for e, _, _ in intervals if e.is_management)
    return False, False, mgmt_all, len(intervals)


def _check_employee_declarations(
    employee: Employee,
    declarations: list[VehicleDeclaration],
    program: FavrProgramConfig,
    std_cost: Decimal,
    store: SnapshotStore,
) -> list[ComplianceViolation]:
    """Validate Rev. Proc. 2019-46 §6.05 and §6.06 rules for a single employee."""
    violations: list[ComplianceViolation] = []
    tax_year = program.tax_year
    rules = store.irs_params["statutory_rules"]
    deadline_days = int(rules["declaration_deadline_days"])
    min_cost_pct = Decimal(str(rules["min_employee_vehicle_cost_pct"]))

    emp_decls = sorted(
        [d for d in declarations if d.employee_id == employee.employee_id],
        key=lambda d: d.submitted_date,
    )
    if not emp_decls:
        violations.append(
            ComplianceViolation(
                rule_id="IRS-6.06-DECLARATION-30D",
                severity="ERROR",
                scope="employee",
                employee_id=employee.employee_id,
                citation="Rev. Proc. 2019-46 §6.06(1)",
                message="Missing required initial/annual §6.06 written vehicle declaration.",
            )
        )
        return violations

    # Check timing: continuing employees (hired before tax_year) need annual renewal within 30 days of Jan 1,
    # unless an initial coverage declaration started in tax_year.
    hired_prior_year = employee.hire_date < date(tax_year, 1, 1)
    if hired_prior_year:
        annual_decls = [
            d for d in emp_decls
            if d.declaration_type == "annual" and d.coverage_start_date.year == tax_year
        ]
        initial_this_year = [
            d for d in emp_decls
            if d.declaration_type == "initial" and d.coverage_start_date.year == tax_year
        ]
        if annual_decls:
            primary_decl = annual_decls[0]
            jan1 = date(tax_year, 1, 1)
            if (primary_decl.submitted_date - jan1).days > deadline_days:
                violations.append(
                    ComplianceViolation(
                        rule_id="IRS-6.06-DECLARATION-30D",
                        severity="ERROR",
                        scope="employee",
                        employee_id=employee.employee_id,
                        citation="Rev. Proc. 2019-46 §6.06(2)",
                        message=(
                            f"Annual §6.06 declaration submitted on {primary_decl.submitted_date}, "
                            f"past the 30-day deadline ({date(tax_year, 1, 31)})."
                        ),
                    )
                )
        elif initial_this_year:
            primary_decl = initial_this_year[0]
            if (primary_decl.submitted_date - primary_decl.coverage_start_date).days > deadline_days:
                violations.append(
                    ComplianceViolation(
                        rule_id="IRS-6.06-DECLARATION-30D",
                        severity="ERROR",
                        scope="employee",
                        employee_id=employee.employee_id,
                        citation="Rev. Proc. 2019-46 §6.06(1)",
                        message=(
                            f"Initial §6.06 declaration submitted {(primary_decl.submitted_date - primary_decl.coverage_start_date).days} "
                            f"days after coverage start (max 30 days)."
                        ),
                    )
                )
        else:
            violations.append(
                ComplianceViolation(
                    rule_id="IRS-6.06-DECLARATION-30D",
                    severity="ERROR",
                    scope="employee",
                    employee_id=employee.employee_id,
                    citation="Rev. Proc. 2019-46 §6.06(2)",
                    message=f"Continuing employee missing {tax_year} annual §6.06 vehicle declaration.",
                )
            )
            primary_decl = emp_decls[-1]
    else:
        initial_decls = [d for d in emp_decls if d.declaration_type == "initial"]
        primary_decl = initial_decls[0] if initial_decls else emp_decls[0]
        if primary_decl.declaration_type != "initial":
            violations.append(
                ComplianceViolation(
                    rule_id="IRS-6.06-DECLARATION-30D",
                    severity="ERROR",
                    scope="employee",
                    employee_id=employee.employee_id,
                    citation="Rev. Proc. 2019-46 §6.06(1)",
                    message="Mid-year participant missing initial §6.06 declaration.",
                )
            )
        delta_days = (primary_decl.submitted_date - primary_decl.coverage_start_date).days
        if delta_days > deadline_days or delta_days < -30:
            violations.append(
                ComplianceViolation(
                    rule_id="IRS-6.06-DECLARATION-30D",
                    severity="ERROR",
                    scope="employee",
                    employee_id=employee.employee_id,
                    citation="Rev. Proc. 2019-46 §6.06(1)",
                    message=(
                        f"Initial §6.06 declaration submitted {delta_days} days after coverage start "
                        f"({primary_decl.coverage_start_date}); limit is 30 days."
                    ),
                )
            )

    # Check every declaration provided in the tax year for vehicle age, 90% cost, insurance, and attestation
    relevant_decls = [
        d for d in emp_decls if d.coverage_start_date.year <= tax_year
    ] or [primary_decl]

    for decl in relevant_decls:
        vehicle_age = tax_year - decl.model_year
        if vehicle_age > program.retention_years:
            violations.append(
                ComplianceViolation(
                    rule_id="IRS-6.05-RETENTION-PERIOD",
                    severity="ERROR",
                    scope="employee",
                    employee_id=employee.employee_id,
                    citation="Rev. Proc. 2019-46 §6.05(4)",
                    message=(
                        f"Vehicle {decl.model_year} {decl.make} {decl.model} is {vehicle_age} years old "
                        f"in {tax_year}, exceeding {program.retention_years}-year retention period."
                    ),
                )
            )

        std_basis = (
            q_cent(decl.first_year_standard_auto_cost)
            if decl.first_year_standard_auto_cost is not None
            else std_cost
        )
        emp_cost_basis = q_cent(decl.cost_as_new if decl.cost_as_new is not None else decl.purchase_or_cap_cost)
        min_required_cost = q_cent(std_basis * min_cost_pct)
        if emp_cost_basis < min_required_cost:
            violations.append(
                ComplianceViolation(
                    rule_id="IRS-6.05-MIN-EMP-COST",
                    severity="ERROR",
                    scope="employee",
                    employee_id=employee.employee_id,
                    citation="Rev. Proc. 2019-46 §6.05(3)",
                    message=(
                        f"Employee vehicle cost as new ${emp_cost_basis} is below 90% of first-year standard auto cost "
                        f"(${min_required_cost} of ${std_basis})."
                    ),
                )
            )

        if not decl.insurance_limits_verified:
            violations.append(
                ComplianceViolation(
                    rule_id="IRS-6.05-INSURANCE-LIMITS",
                    severity="ERROR",
                    scope="employee",
                    employee_id=employee.employee_id,
                    citation="Rev. Proc. 2019-46 §6.05(5)",
                    message=(
                        f"Proof of required program insurance limits ({program.required_insurance_limits}) "
                        "not verified."
                    ),
                )
            )

        if not decl.no_prohibited_depreciation_attested:
            violations.append(
                ComplianceViolation(
                    rule_id="IRS-6.06-DECLARATION-30D",
                    severity="ERROR",
                    scope="employee",
                    employee_id=employee.employee_id,
                    citation="Rev. Proc. 2019-46 §6.06(1)(e)",
                    message="Employee did not attest against prohibited MACRS/actual-expense depreciation.",
                )
            )

    return violations


def evaluate_program_compliance(
    program: FavrProgramConfig,
    employees: list[Employee],
    declarations: list[VehicleDeclaration],
    mileage_summary: dict[str, EmployeeMileageSummary],
    store: SnapshotStore,
    payor_qualifying_employees: list[Employee] | None = None,
) -> ComplianceReport:
    """Evaluate all Rev. Proc. 2019-46 §6 plan-level and employee-level requirements."""
    violations: list[ComplianceViolation] = []
    rules = store.irs_params["statutory_rules"]
    std_auto = resolve_standard_auto(program, store)
    std_cost = q_cent(std_auto.invoice_price if std_auto.invoice_price is not None else std_auto.msrp)
    max_std_cost = store.get_max_standard_auto_cost(program.tax_year)

    # Plan-level checks (including §6.02(6) lower of federal limit and 95% of local invoice + sales tax)
    from .calculator import evaluate_standard_auto_ceiling

    retention = max(1, program.retention_years)
    chosen_basis = (
        q_cent(program.standard_auto_cost_override)
        if program.standard_auto_cost_override is not None
        else std_cost
    )
    local_ceiling_cost = chosen_basis
    min_statutory_bound = max_std_cost
    for emp in employees:
        ann_tax, _, _ = store.get_dmv_and_tax(
            emp.residence.state, std_cost, retention, zip_code=emp.residence.zip_code
        )
        c_basis, local_total, stat_bound = evaluate_standard_auto_ceiling(
            program, std_auto, q_cent(ann_tax), store
        )
        chosen_basis = c_basis
        if local_total > local_ceiling_cost:
            local_ceiling_cost = local_total
        if stat_bound < min_statutory_bound:
            min_statutory_bound = stat_bound
    effective_ceiling_test_cost = local_ceiling_cost if std_auto.invoice_price is not None else chosen_basis
    if (
        chosen_basis > min_statutory_bound
        or effective_ceiling_test_cost > max_std_cost
        or std_cost > max_std_cost
    ):
        citation = store.get_tax_year_params(program.tax_year)["max_standard_auto_citation"]
        violations.append(
            ComplianceViolation(
                rule_id="IRS-6.02-MAX-STD-COST",
                severity="ERROR",
                scope="plan",
                citation=f"Rev. Proc. 2019-46 §6.02(6) & {citation}",
                message=(
                    f"Standard automobile cost ${chosen_basis} (local invoice+tax ${effective_ceiling_test_cost}) "
                    f"exceeds §6.02(6) statutory limit ${min_statutory_bound}."
                ),
            )
        )

    if program.retention_years < int(rules["min_retention_years"]):
        violations.append(
            ComplianceViolation(
                rule_id="IRS-6.05-RETENTION-PERIOD",
                severity="ERROR",
                scope="plan",
                citation="Rev. Proc. 2019-46 §6.05(4)",
                message=f"Retention period {program.retention_years} years is below statutory 2-year minimum.",
            )
        )

    if program.payment_cadence not in rules["valid_payment_cadences"]:
        violations.append(
            ComplianceViolation(
                rule_id="IRS-6.04-PAYMENT-CADENCE",
                severity="ERROR",
                scope="plan",
                citation="Rev. Proc. 2019-46 §6.04",
                message=f"Payment cadence '{program.payment_cadence}' is not at least quarterly.",
            )
        )

    # Initial employee count & simultaneous coverage check (payor-wide if shared pool provided)
    min_employees = int(rules["min_employees"])
    initial_floor_pool = employees if payor_qualifying_employees is None else list(employees) + [
        e for e in payor_qualifying_employees if e.employee_id not in {x.employee_id for x in employees}
    ]
    initial_min_sim = _min_simultaneous_count(initial_floor_pool, program.tax_year)
    if len(initial_floor_pool) < min_employees or initial_min_sim < min_employees:
        violations.append(
            ComplianceViolation(
                rule_id="IRS-6.01-MIN-EMPLOYEES",
                severity="ERROR",
                scope="plan",
                citation="Rev. Proc. 2019-46 §6.01 & §6.05(1)",
                message=(
                    f"Program requires >= {min_employees} employees covered at all times during the year "
                    f"(roster={len(initial_floor_pool)}, min simultaneous coverage={initial_min_sim})."
                ),
            )
        )

    # Per-employee checks
    disqualified_ids: set[str] = set()
    min_annual_miles_floor = Decimal(str(rules["min_annual_business_miles"]))
    min_prog_pct = Decimal(str(rules["min_program_mileage_pct"]))

    for emp in employees:
        emp_errors = False

        if emp.is_control_employee:
            emp_errors = True
            violations.append(
                ComplianceViolation(
                    rule_id="IRS-6.05-CONTROL-EMPLOYEE",
                    severity="ERROR",
                    scope="employee",
                    employee_id=emp.employee_id,
                    citation="Rev. Proc. 2019-46 §6.05(2)",
                    message=f"{emp.name} is a control employee and is barred from receiving a FAVR allowance.",
                )
            )

        decl_violations = _check_employee_declarations(emp, declarations, program, std_cost, store)
        if any(v.severity == "ERROR" for v in decl_violations):
            emp_errors = True
        violations.extend(decl_violations)

        # Mileage threshold check
        _, _, proration_factor = compute_coverage_proration(emp, program.tax_year)
        required_miles = q_cent(
            max(min_annual_miles_floor, min_prog_pct * Decimal(program.projected_annual_business_miles))
            * proration_factor
        )
        msum = mileage_summary.get(emp.employee_id)
        substantiated = msum.substantiated_business_miles if msum else Decimal("0.00")
        if substantiated < required_miles:
            emp_errors = True
            violations.append(
                ComplianceViolation(
                    rule_id="IRS-6.05-MIN-MILEAGE",
                    severity="ERROR",
                    scope="employee",
                    employee_id=emp.employee_id,
                    citation="Rev. Proc. 2019-46 §6.05(6)",
                    message=(
                        f"{emp.name} substantiated {substantiated} business miles, below required "
                        f"minimum {required_miles} miles."
                    ),
                )
            )

        if msum and not msum.odometer_consistent:
            emp_errors = True
            violations.append(
                ComplianceViolation(
                    rule_id="IRC-274D-ODOMETER",
                    severity="ERROR",
                    scope="employee",
                    employee_id=emp.employee_id,
                    citation="IRC §274(d) & Rev. Proc. 2019-46 §6.06",
                    message=(
                        f"{emp.name} substantiated business miles ({substantiated}) exceed annual odometer "
                        f"delta ({msum.odometer_delta})."
                    ),
                )
            )

        if emp_errors:
            disqualified_ids.add(emp.employee_id)

    qualifying_employees = [e for e in employees if e.employee_id not in disqualified_ids]
    floor_qualifying = (
        qualifying_employees if payor_qualifying_employees is None else payor_qualifying_employees
    )
    min_sim_qualifying = _min_simultaneous_count(floor_qualifying, program.tax_year)

    if (len(initial_floor_pool) >= min_employees and initial_min_sim >= min_employees) and (
        len(floor_qualifying) < min_employees or min_sim_qualifying < min_employees
    ):
        violations.append(
            ComplianceViolation(
                rule_id="IRS-6.01-MIN-EMPLOYEES",
                severity="ERROR",
                scope="plan",
                citation="Rev. Proc. 2019-46 §6.01 & §6.05(1)",
                message=(
                    f"After individual disqualifications, qualifying simultaneous headcount dropped to "
                    f"{min_sim_qualifying} (< {min_employees}), disqualifying the FAVR plan."
                ),
            )
        )

    # Majority management check against this particular allowance over time (§6.05(2))
    check_pool = qualifying_employees if qualifying_employees else employees
    mgmt_breach, mgmt_tied, mgmt_count, pool_count = _evaluate_management_majority_over_time(
        check_pool, program.tax_year
    )
    if pool_count > 0:
        if mgmt_breach:
            violations.append(
                ComplianceViolation(
                    rule_id="IRS-6.05-MAJORITY-MANAGEMENT",
                    severity="ERROR",
                    scope="plan",
                    citation="Rev. Proc. 2019-46 §6.05(2)",
                    message=(
                        f"Management employees ({mgmt_count}/{pool_count}) comprise a majority (>50%) "
                        "of covered FAVR participants during the plan year."
                    ),
                )
            )
        elif mgmt_tied:
            violations.append(
                ComplianceViolation(
                    rule_id="IRS-6.05-MAJORITY-MANAGEMENT",
                    severity="WARNING",
                    scope="plan",
                    citation="Rev. Proc. 2019-46 §6.05(2)",
                    message=(
                        f"Management employees ({mgmt_count}/{pool_count}) are 50% of participants at an effective date; "
                        "any non-management departure will disqualify the plan."
                    ),
                )
            )

    plan_errors = [v for v in violations if v.scope == "plan" and v.severity == "ERROR"]
    plan_compliant = len(plan_errors) == 0 and len(floor_qualifying) >= min_employees and min_sim_qualifying >= min_employees

    employee_status = {
        emp.employee_id: (plan_compliant and emp.employee_id not in disqualified_ids)
        for emp in employees
    }

    return ComplianceReport(
        tax_year=program.tax_year,
        plan_compliant=plan_compliant,
        initial_covered_count=len(employees),
        qualifying_covered_count=len(qualifying_employees),
        min_simultaneous_qualifying=min_sim_qualifying,
        management_count=mgmt_count,
        disqualified_employee_ids=sorted(disqualified_ids),
        employee_status=employee_status,
        violations=violations,
    )


def reconcile_annual_payroll(
    program: FavrProgramConfig,
    employees: list[Employee],
    rates: dict[str, DriverRate],
    compliance_report: ComplianceReport,
    valid_trips: list[MileageTrip],
    store: SnapshotStore,
) -> list[PeriodReconciliation]:
    """Reconcile tax-free vs. W-2 taxable wages to the exact penny for every driver."""
    trips_by_emp: dict[str, list[MileageTrip]] = {e.employee_id: [] for e in employees}
    for trip in valid_trips:
        if trip.employee_id in trips_by_emp:
            trips_by_emp[trip.employee_id].append(trip)

    results: list[PeriodReconciliation] = []
    for emp in employees:
        rate = rates[emp.employee_id]
        emp_trips = trips_by_emp.get(emp.employee_id, [])
        substantiated_miles = q_cent(sum((t.miles for t in emp_trips), Decimal("0.00")))

        fixed_paid = q_cent(rate.breakdown.prorated_annual_fixed_payment)
        variable_paid = q_cent(substantiated_miles * rate.breakdown.variable_rate_per_mile)

        high_mileage_paid = Decimal("0.00")
        if program.optional_high_mileage_rate > Decimal("0") and program.high_mileage_threshold is not None:
            excess_miles = max(Decimal("0.00"), substantiated_miles - Decimal(program.high_mileage_threshold))
            high_mileage_paid = q_cent(excess_miles * program.optional_high_mileage_rate)

        total_favr_paid = q_cent(fixed_paid + variable_paid + high_mileage_paid)

        # Compute IRS standard mileage cap trip-by-trip (captures July 1, 2026 72.5c -> 76.0c change)
        irs_cap = Decimal("0.00")
        for t in emp_trips:
            irs_rate = store.get_irs_standard_mileage_rate(program.tax_year, t.trip_date)
            irs_cap += t.miles * irs_rate
        irs_cap = q_cent(irs_cap)

        is_compliant = compliance_report.employee_status.get(emp.employee_id, False)
        base_favr = q_cent(fixed_paid + variable_paid)

        if is_compliant:
            tax_free = base_favr
            taxable_excess = Decimal("0.00")
        else:
            # Excess over IRS standard mileage rate becomes taxable W-2 wages
            tax_free = min(base_favr, irs_cap)
            taxable_excess = q_cent(max(Decimal("0.00"), base_favr - tax_free))

        total_taxable = q_cent(high_mileage_paid + taxable_excess)
        employer_fica = q_cent(total_taxable * EMPLOYER_FICA_RATE)

        results.append(
            PeriodReconciliation(
                employee_id=emp.employee_id,
                employee_name=emp.name,
                compliant=is_compliant,
                substantiated_miles=substantiated_miles,
                fixed_paid=fixed_paid,
                variable_paid=variable_paid,
                high_mileage_paid=high_mileage_paid,
                total_favr_paid=total_favr_paid,
                irs_standard_mileage_cap=irs_cap,
                tax_free_reimbursement=tax_free,
                taxable_high_mileage_wages=high_mileage_paid,
                taxable_noncompliant_excess=taxable_excess,
                total_taxable_wages=total_taxable,
                employer_fica_tax=employer_fica,
            )
        )
    return results

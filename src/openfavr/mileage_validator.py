"""IRC §274(d) mileage log auditor, CSV importer, and §6.06 / §6.07 declaration generator."""

from __future__ import annotations

import csv
import hashlib
import io
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path

from .models import (
    DriverRate,
    Employee,
    EmployeeMileageSummary,
    FavrProgramConfig,
    MileageAuditResult,
    MileageTrip,
    PeriodReconciliation,
    TripAuditIssue,
    VehicleDeclaration,
    q_cent,
)
from .calculator import compute_coverage_proration


VAGUE_PURPOSES = {"", "business", "work", "misc", "n/a", "na", "none", "trip", "drive", "-"}

# Column aliases supporting OpenFAVR CSV + common exports (MileIQ, Stride, Everlance)
COLUMN_ALIASES = {
    "trip_id": ["trip_id", "id", "trip id"],
    "employee_id": ["employee_id", "emp_id", "driver_id", "employee id"],
    "trip_date": ["trip_date", "date", "start_date", "start date", "trip date"],
    "submitted_date": ["submitted_date", "logged_date", "created_at", "submitted date", "end date", "end_date"],
    "origin": ["origin", "start_location", "start location", "from", "start address", "start"],
    "destination": ["destination", "end_location", "end location", "to", "end address", "end"],
    "business_purpose": ["business_purpose", "purpose", "notes", "category_notes", "memo"],
    "miles": ["miles", "distance", "business_miles", "distance (mi)"],
    "classification": ["classification", "category", "type"],
}


def _resolve_col(headers_lower: dict[str, str], field: str) -> str | None:
    for alias in COLUMN_ALIASES[field]:
        if alias in headers_lower:
            return headers_lower[alias]
    return None


def parse_mileage_csv(
    csv_path_or_text: Path | str,
    default_employee_id: str = "EMP001",
    allow_file_path: bool = True,
    received_date: date | None = None,
) -> list[MileageTrip]:
    """Parse mileage trip CSV supporting OpenFAVR, MileIQ, Stride, and Everlance column aliases."""
    if isinstance(csv_path_or_text, Path):
        if not allow_file_path:
            raise ValueError("File paths are not allowed for raw CSV text inputs")
        text = csv_path_or_text.read_text(encoding="utf-8")
    elif (
        allow_file_path
        and isinstance(csv_path_or_text, str)
        and "\n" not in csv_path_or_text
        and len(csv_path_or_text) < 260
        and Path(csv_path_or_text).exists()
    ):
        text = Path(csv_path_or_text).read_text(encoding="utf-8")
    else:
        text = str(csv_path_or_text)

    if not allow_file_path and isinstance(csv_path_or_text, str) and "\n" not in csv_path_or_text and "," not in csv_path_or_text:
        return []

    reader = csv.DictReader(io.StringIO(text.strip()))
    if not reader.fieldnames:
        return []
    headers_lower = {h.strip().lower(): h for h in reader.fieldnames}

    col_map = {field: _resolve_col(headers_lower, field) for field in COLUMN_ALIASES}
    trips: list[MileageTrip] = []
    default_sub_iso = (received_date or date.today()).isoformat()
    auto_key_counts: Counter[str] = Counter()
    for _idx, row in enumerate(reader, start=1):
        emp_id = (row.get(col_map["employee_id"] or "") or default_employee_id).strip()
        raw_trip_date = (row.get(col_map["trip_date"] or "") or "").strip()
        raw_sub_date = (row.get(col_map["submitted_date"] or "") or default_sub_iso).strip()
        origin = (row.get(col_map["origin"] or "") or "").strip()
        destination = (row.get(col_map["destination"] or "") or "").strip()
        purpose = (row.get(col_map["business_purpose"] or "") or "").strip()
        raw_miles = (row.get(col_map["miles"] or "") or "0").strip()
        raw_class = (row.get(col_map["classification"] or "") or "business").strip().lower()
        if raw_class in ("business", "biz", "work"):
            classification = "business"
        elif raw_class in ("commute", "commuting"):
            classification = "commute"
        elif raw_class in ("personal", "non-business", "nonbusiness"):
            classification = "personal"
        else:
            classification = "unknown"

        explicit_id = (row.get(col_map["trip_id"] or "") or "").strip()
        if explicit_id:
            trip_id = explicit_id
        else:
            row_sig = f"{emp_id}|{raw_trip_date}|{raw_sub_date}|{origin}|{destination}|{purpose}|{raw_miles}|{classification}"
            auto_key_counts[row_sig] += 1
            digest = hashlib.sha256(f"{row_sig}|{auto_key_counts[row_sig]}".encode("utf-8")).hexdigest()[:12]
            trip_id = f"{emp_id}-AUTO-{digest}"

        trips.append(
            MileageTrip(
                trip_id=trip_id,
                employee_id=emp_id,
                trip_date=date.fromisoformat(raw_trip_date[:10]),
                submitted_date=date.fromisoformat(raw_sub_date[:10]),
                origin=origin,
                destination=destination,
                business_purpose=purpose,
                miles=Decimal(raw_miles),
                classification=classification,
            )
        )
    return trips


def audit_mileage_logs(
    trips: list[MileageTrip],
    employees: list[Employee],
    declarations: list[VehicleDeclaration],
    program: FavrProgramConfig,
    as_of_date: date | None = None,
    substantiation_window_days: int = 60,
) -> MileageAuditResult:
    """Audit mileage logs against IRC §274(d), Treas. Reg. §1.62-2 (60-day rule), and odometer deltas."""
    emp_map = {e.employee_id: e for e in employees}
    valid_trips: list[MileageTrip] = []
    rejected_trips: list[MileageTrip] = []
    issues: list[TripAuditIssue] = []

    seen_keys: set[tuple[str, date, str, Decimal]] = set()
    route_month_counts: Counter[tuple[str, int, int, str, str, Decimal]] = Counter()
    for t in trips:
        if t.classification == "business":
            route_month_counts[
                (t.employee_id, t.trip_date.year, t.trip_date.month, t.origin.lower(), t.destination.lower(), t.miles)
            ] += 1

    per_emp_valid: dict[str, list[MileageTrip]] = defaultdict(list)
    per_emp_rejected: dict[str, list[MileageTrip]] = defaultdict(list)

    for trip in trips:
        trip_errors: list[TripAuditIssue] = []

        emp = emp_map.get(trip.employee_id)
        if emp is None:
            trip_errors.append(
                TripAuditIssue(
                    trip_id=trip.trip_id,
                    employee_id=trip.employee_id,
                    severity="ERROR",
                    rule_id="ROSTER-UNKNOWN-EMP",
                    citation="Rev. Proc. 2019-46 §6.05",
                    message=f"Trip references employee_id '{trip.employee_id}' not found on active FAVR roster.",
                )
            )
        if trip.trip_date.year != program.tax_year:
            trip_errors.append(
                TripAuditIssue(
                    trip_id=trip.trip_id,
                    employee_id=trip.employee_id,
                    severity="ERROR",
                    rule_id="IRC-274D-OUTSIDE-TAX-YEAR",
                    citation="IRC §274(d) & Rev. Proc. 2019-46 §6",
                    message=f"Trip date {trip.trip_date} is outside program tax year {program.tax_year}.",
                )
            )
        if as_of_date is not None and (trip.trip_date > as_of_date or trip.submitted_date > as_of_date):
            trip_errors.append(
                TripAuditIssue(
                    trip_id=trip.trip_id,
                    employee_id=trip.employee_id,
                    severity="ERROR",
                    rule_id="IRC-274D-AFTER-CUTOFF",
                    citation="IRC §274(d)",
                    message=(
                        f"Trip ({trip.trip_date}) or submission ({trip.submitted_date}) exceeds audit cutoff {as_of_date}."
                    ),
                )
            )
        if emp is not None and (
            trip.trip_date < emp.hire_date
            or (emp.termination_date is not None and trip.trip_date > emp.termination_date)
        ):
            trip_errors.append(
                TripAuditIssue(
                    trip_id=trip.trip_id,
                    employee_id=trip.employee_id,
                    severity="ERROR",
                    rule_id="IRS-6.05-OUTSIDE-EMPLOYMENT",
                    citation="Rev. Proc. 2019-46 §6.05",
                    message=(
                        f"Trip date {trip.trip_date} falls outside employment window "
                        f"({emp.hire_date}..{emp.termination_date or 'active'})."
                    ),
                )
            )

        if trip.classification == "unknown":
            trip_errors.append(
                TripAuditIssue(
                    trip_id=trip.trip_id,
                    employee_id=trip.employee_id,
                    severity="ERROR",
                    rule_id="IRC-274D-UNKNOWN-CLASSIFICATION",
                    citation="IRC §274(d) & Treas. Reg. §1.274-5T",
                    message="Trip uses unrecognized classification; explicit 'business' category required.",
                )
            )
        elif trip.classification != "business":
            trip_errors.append(
                TripAuditIssue(
                    trip_id=trip.trip_id,
                    employee_id=trip.employee_id,
                    severity="ERROR",
                    rule_id="IRC-274D-NONBUSINESS",
                    citation="IRC §274(d) & Treas. Reg. §1.274-5T",
                    message=f"Trip classified as '{trip.classification}' (non-deductible commuting/personal).",
                )
            )

        if trip.miles <= Decimal("0") or trip.miles > Decimal("1000"):
            trip_errors.append(
                TripAuditIssue(
                    trip_id=trip.trip_id,
                    employee_id=trip.employee_id,
                    severity="ERROR",
                    rule_id="IRC-274D-MILES-RANGE",
                    citation="IRC §274(d)",
                    message=f"Implausible trip distance: {trip.miles} miles.",
                )
            )

        if not trip.destination.strip() or not trip.origin.strip():
            trip_errors.append(
                TripAuditIssue(
                    trip_id=trip.trip_id,
                    employee_id=trip.employee_id,
                    severity="ERROR",
                    rule_id="IRC-274D-DESTINATION",
                    citation="IRC §274(d) & Treas. Reg. §1.274-5T(b)(2)",
                    message="Missing trip origin or destination.",
                )
            )

        if trip.business_purpose.strip().lower() in VAGUE_PURPOSES or len(trip.business_purpose.strip()) < 4:
            trip_errors.append(
                TripAuditIssue(
                    trip_id=trip.trip_id,
                    employee_id=trip.employee_id,
                    severity="ERROR",
                    rule_id="IRC-274D-PURPOSE",
                    citation="IRC §274(d) & Treas. Reg. §1.274-5T(b)(2)",
                    message=f"Missing or overly vague business purpose: '{trip.business_purpose}'.",
                )
            )

        lag_days = (trip.submitted_date - trip.trip_date).days
        if lag_days > substantiation_window_days:
            trip_errors.append(
                TripAuditIssue(
                    trip_id=trip.trip_id,
                    employee_id=trip.employee_id,
                    severity="ERROR",
                    rule_id="TREAS-1.62-2-60D",
                    citation="Treas. Reg. §1.62-2(g)(2)(i) (60-Day Safe Harbor)",
                    message=(
                        f"Submitted {lag_days} days after trip date ({trip.trip_date}), exceeding "
                        f"{substantiation_window_days}-day accountable plan window."
                    ),
                )
            )
        elif lag_days < 0:
            trip_errors.append(
                TripAuditIssue(
                    trip_id=trip.trip_id,
                    employee_id=trip.employee_id,
                    severity="ERROR",
                    rule_id="IRC-274D-FUTURE-TRIP",
                    citation="IRC §274(d)",
                    message=f"Submitted date ({trip.submitted_date}) precedes trip date ({trip.trip_date}).",
                )
            )

        dup_key = (trip.employee_id, trip.trip_date, trip.destination.strip().lower(), trip.miles)
        if dup_key in seen_keys:
            trip_errors.append(
                TripAuditIssue(
                    trip_id=trip.trip_id,
                    employee_id=trip.employee_id,
                    severity="ERROR",
                    rule_id="IRC-274D-DUPLICATE",
                    citation="IRC §274(d)",
                    message="Duplicate trip entry (same employee, date, destination, and miles).",
                )
            )
        else:
            seen_keys.add(dup_key)

        # Commute pattern warning (non-fatal warning)
        rm_key = (
            trip.employee_id,
            trip.trip_date.year,
            trip.trip_date.month,
            trip.origin.lower(),
            trip.destination.lower(),
            trip.miles,
        )
        if route_month_counts[rm_key] > 15:
            issues.append(
                TripAuditIssue(
                    trip_id=trip.trip_id,
                    employee_id=trip.employee_id,
                    severity="WARNING",
                    rule_id="IRC-274D-COMMUTE-PATTERN",
                    citation="Treas. Reg. §1.262-1(b)(5)",
                    message=(
                        f"Repeated identical route ({trip.origin} -> {trip.destination}, {trip.miles} mi) "
                        f"logged {route_month_counts[rm_key]}x in {trip.trip_date.year}-{trip.trip_date.month:02d}; "
                        "verify not nondeductible commuting."
                    ),
                )
            )

        if trip_errors:
            issues.extend(trip_errors)
            rejected_trips.append(trip)
            per_emp_rejected[trip.employee_id].append(trip)
        else:
            valid_trips.append(trip)
            per_emp_valid[trip.employee_id].append(trip)

    # Build per-employee summaries, odometer consistency, and pacing alerts
    decls_by_emp: dict[str, list[VehicleDeclaration]] = defaultdict(list)
    for d in declarations:
        decls_by_emp[d.employee_id].append(d)

    ref_date = as_of_date or date(program.tax_year, 12, 31)
    by_employee: dict[str, EmployeeMileageSummary] = {}

    for emp in employees:
        v_trips = per_emp_valid.get(emp.employee_id, [])
        r_trips = per_emp_rejected.get(emp.employee_id, [])
        sub_miles = q_cent(sum((t.miles for t in v_trips), Decimal("0.00")))
        h1_miles = q_cent(sum((t.miles for t in v_trips if t.trip_date.month <= 6), Decimal("0.00")))
        h2_miles = q_cent(sum((t.miles for t in v_trips if t.trip_date.month >= 7), Decimal("0.00")))
        rej_miles = q_cent(sum((t.miles for t in r_trips), Decimal("0.00")))

        _, days_in_year, proration_factor = compute_coverage_proration(emp, program.tax_year)
        required_min = q_cent(
            max(Decimal("5000"), Decimal("0.80") * Decimal(program.projected_annual_business_miles))
            * proration_factor
        )
        meets_min = sub_miles >= required_min

        # Pacing check relative to elapsed coverage days
        cov_start = max(date(program.tax_year, 1, 1), emp.hire_date)
        cov_end = min(ref_date, emp.termination_date or date(program.tax_year, 12, 31))
        elapsed_days = max(1, (cov_end - cov_start).days + 1) if cov_end >= cov_start else 0
        expected_to_date = (
            q_cent(required_min * (Decimal(elapsed_days) / Decimal(max(1, int(days_in_year * float(proration_factor))))))
            if elapsed_days > 0 and proration_factor > 0
            else Decimal("0.00")
        )
        pacing_alert = sub_miles < expected_to_date

        # Odometer delta sanity check if at least 2 declarations with odometer readings exist
        emp_decls = sorted(decls_by_emp.get(emp.employee_id, []), key=lambda d: d.submitted_date)
        odo_delta: int | None = None
        odo_consistent = True
        if len(emp_decls) >= 2:
            odo_delta = emp_decls[-1].odometer_reading - emp_decls[0].odometer_reading
            if odo_delta < 0 or sub_miles > Decimal(odo_delta):
                odo_consistent = False
                issues.append(
                    TripAuditIssue(
                        trip_id="ODOMETER-CHECK",
                        employee_id=emp.employee_id,
                        severity="ERROR",
                        rule_id="IRC-274D-ODOMETER",
                        citation="IRC §274(d) & Rev. Proc. 2019-46 §6.06",
                        message=(
                            f"Substantiated business miles ({sub_miles}) exceed recorded odometer delta "
                            f"({odo_delta} mi between {emp_decls[0].submitted_date} and {emp_decls[-1].submitted_date})."
                        ),
                    )
                )

        by_employee[emp.employee_id] = EmployeeMileageSummary(
            employee_id=emp.employee_id,
            total_submitted_trips=len(v_trips) + len(r_trips),
            valid_trip_count=len(v_trips),
            rejected_trip_count=len(r_trips),
            substantiated_business_miles=sub_miles,
            h1_substantiated_miles=h1_miles,
            h2_substantiated_miles=h2_miles,
            rejected_miles=rej_miles,
            required_min_miles=required_min,
            meets_min_mileage=meets_min,
            pacing_alert=pacing_alert,
            odometer_consistent=odo_consistent,
            odometer_delta=odo_delta,
        )

    return MileageAuditResult(
        valid_trips=valid_trips,
        rejected_trips=rejected_trips,
        issues=issues,
        by_employee=by_employee,
    )


def generate_section_606_form(
    program: FavrProgramConfig,
    employee: Employee,
    std_auto_cost: Decimal,
    declaration: VehicleDeclaration | None = None,
) -> str:
    """Generate a Rev. Proc. 2019-46 §6.06 written vehicle declaration template/record."""
    min_cost = q_cent(std_auto_cost * Decimal("0.90"))
    decl_type = declaration.declaration_type.upper() if declaration else "INITIAL / ANNUAL"
    make = declaration.make if declaration else "[Make]"
    model = declaration.model if declaration else "[Model]"
    year = str(declaration.model_year) if declaration else "[Model Year]"
    vin = (declaration.vin or "[VIN]") if declaration else "[VIN]"
    odo = f"{declaration.odometer_reading:,}" if declaration else "[Current Odometer]"
    cost = f"${declaration.purchase_or_cap_cost:,.2f}" if declaration else "[Purchase Price / Gross Cap Cost]"
    ins = declaration.insurance_limits_str if declaration else program.required_insurance_limits
    sub_date = str(declaration.submitted_date) if declaration else "[YYYY-MM-DD]"

    return (
        f"# IRS Rev. Proc. 2019-46 §6.06 Employee Vehicle Declaration ({decl_type})\n\n"
        f"- **Program:** {program.program_name} (Tax Year {program.tax_year})\n"
        f"- **Employee:** {employee.name} (`{employee.employee_id}`)\n"
        f"- **Residence Locality:** {employee.residence.city}, {employee.residence.state}\n"
        f"- **Filing Deadline:** Within **30 days** of coverage start (initial) or within **30 days** of Jan 1 (annual renewal)\n"
        f"- **Submitted Date:** {sub_date}\n\n"
        f"## Vehicle & Insurance Details\n"
        f"- **Make / Model / Year:** {year} {make} {model}\n"
        f"- **VIN:** `{vin}`\n"
        f"- **Purchase Price / Gross Capitalized Lease Cost:** {cost} (Minimum 90% threshold: `${min_cost:,.2f}`)\n"
        f"- **Starting Odometer Reading:** {odo} miles\n"
        f"- **Verified Insurance Limits:** {ins} (Program minimum: `{program.required_insurance_limits}`)\n\n"
        f"## Statutory Attestation (Rev. Proc. 2019-46 §6.06(1)(e))\n"
        f"I attest that I have not claimed, and will not claim, deductions for depreciation or lease payments "
        f"under MACRS or actual-expense rules in a manner prohibited by IRS Rev. Proc. 2019-46 §6.05–§6.06 while "
        f"covered by this FAVR allowance, and that I maintain contemporaneous business mileage records satisfying IRC §274(d).\n"
    )


def generate_section_607_depreciation_statement(
    program: FavrProgramConfig,
    employee: Employee,
    driver_rate: DriverRate,
    reconciliation: PeriodReconciliation,
) -> str:
    """Generate the employer's Rev. Proc. 2019-46 §6.07 year-end depreciation statement."""
    b = driver_rate.breakdown
    dep_in_fixed = q_cent(
        b.annual_depreciation * b.effective_business_use_pct * driver_rate.proration_factor
    )
    return (
        f"# IRS Rev. Proc. 2019-46 §6.07 Annual Depreciation Statement\n\n"
        f"- **Employer Program:** {program.program_name} (Tax Year {program.tax_year})\n"
        f"- **Issued To:** {employee.name} (`{employee.employee_id}`)\n"
        f"- **Statutory Issue Deadline:** Within **30 days** after December 31, {program.tax_year} "
        f"(by January 30, {program.tax_year + 1})\n\n"
        f"## Annual Reimbursement & Depreciation Summary\n"
        f"- **Annual Depreciation Component in Standard Auto Fixed Cost:** `${b.annual_depreciation:,.2f}` "
        f"({b.residual_source}, residual `{b.residual_pct:.0%}`)\n"
        f"- **Effective Business-Use Percentage Applied:** `{b.effective_business_use_pct:.2%}` "
        f"(capped at 75% per §6.03(3))\n"
        f"- **Proration Factor:** `{driver_rate.proration_factor}` ({driver_rate.covered_days}/{driver_rate.days_in_year} days)\n"
        f"- **Depreciation Included in {program.tax_year} Fixed Payments:** `${dep_in_fixed:,.2f}`\n"
        f"- **Total Tax-Free FAVR Reimbursements:** `${reconciliation.tax_free_reimbursement:,.2f}`\n"
        f"- **Taxable W-2 Wages (High-Mileage / Non-Compliant Excess):** `${reconciliation.total_taxable_wages:,.2f}`\n\n"
        f"## Required Tax Notice (Rev. Proc. 2019-46 §6.07(2))\n"
        f"For federal income tax purposes, you may not claim MACRS accelerated depreciation, Section 179 expensing, "
        f"or actual-expense deductions on the business use of the covered automobile in any manner inconsistent with "
        f"Rev. Proc. 2019-46 §6.05 and §6.07. Retain this statement with your {program.tax_year} tax records.\n"
    )

"""Four-way CFO program comparison: OpenFAVR vs Commercial SaaS vs IRS CPM vs Flat Allowance."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from .data_loader import SnapshotStore
from .models import (
    DriverRate,
    Employee,
    FavrProgramConfig,
    PeriodReconciliation,
    ProgramAlternative,
    ProgramComparisonReport,
    StateIndemnificationReport,
    q_cent,
)


EMPLOYER_FICA = Decimal("0.0765")
EMPLOYEE_TAX_DRAG = Decimal("0.30")


def compare_programs(
    program: FavrProgramConfig,
    employees: list[Employee],
    rates: dict[str, DriverRate],
    reconciliations: list[PeriodReconciliation],
    indemnification: StateIndemnificationReport,
    store: SnapshotStore,
    commercial_saas_monthly_per_driver: Decimal = Decimal("40.00"),
    flat_allowance_monthly: Decimal = Decimal("600.00"),
) -> ProgramComparisonReport:
    """Compare OpenFAVR against Commercial FAVR SaaS, IRS Standard Mileage, and Flat Allowance."""
    rec_map = {r.employee_id: r for r in reconciliations}
    total_proj_miles = sum(e.projected_annual_business_miles for e in employees)

    # Blend H1/H2 IRS rate equally if comparing full-year projected miles
    h1_rate = store.get_irs_standard_mileage_rate(program.tax_year, date(program.tax_year, 3, 1))
    h2_rate = store.get_irs_standard_mileage_rate(program.tax_year, date(program.tax_year, 9, 1))
    blended_irs_rate = (h1_rate + h2_rate) / Decimal("2")

    favr_total_paid = Decimal("0.00")
    favr_employer_fica = Decimal("0.00")
    favr_emp_tax_drag = Decimal("0.00")
    irs_cpm_total = Decimal("0.00")
    flat_total_paid = Decimal("0.00")

    per_driver_rows: list[dict[str, str]] = []
    for emp in employees:
        rate = rates[emp.employee_id]
        rec = rec_map.get(emp.employee_id)
        if rec and rec.substantiated_miles > 0:
            emp_favr = rec.total_favr_paid
            emp_fica = rec.employer_fica_tax
            emp_tax_drag = q_cent(rec.total_taxable_wages * EMPLOYEE_TAX_DRAG)
            miles_for_cpm = rec.substantiated_miles
            emp_irs_cpm = rec.irs_standard_mileage_cap
        else:
            miles_for_cpm = Decimal(emp.projected_annual_business_miles) * rate.proration_factor
            emp_favr = q_cent(
                rate.breakdown.prorated_annual_fixed_payment
                + (miles_for_cpm * rate.breakdown.variable_rate_per_mile)
            )
            emp_fica = Decimal("0.00")
            emp_tax_drag = Decimal("0.00")
            emp_irs_cpm = q_cent(miles_for_cpm * blended_irs_rate)

        emp_flat = q_cent(flat_allowance_monthly * Decimal("12") * rate.proration_factor)
        favr_total_paid += emp_favr
        favr_employer_fica += emp_fica
        favr_emp_tax_drag += emp_tax_drag
        irs_cpm_total += emp_irs_cpm
        flat_total_paid += emp_flat

        per_driver_rows.append(
            {
                "employee_id": emp.employee_id,
                "name": emp.name,
                "residence": f"{emp.residence.city}, {emp.residence.state}",
                "monthly_fixed": f"{rate.breakdown.monthly_fixed_payment:.2f}",
                "variable_per_mile": f"{rate.breakdown.variable_rate_per_mile:.4f}",
                "openfavr_annual": f"{emp_favr:.2f}",
                "irs_cpm_annual": f"{emp_irs_cpm:.2f}",
                "flat_allowance_annual": f"{emp_flat:.2f}",
            }
        )

    favr_total_paid = q_cent(favr_total_paid)
    favr_employer_fica = q_cent(favr_employer_fica)
    favr_emp_tax_drag = q_cent(favr_emp_tax_drag)
    irs_cpm_total = q_cent(irs_cpm_total)
    flat_total_paid = q_cent(flat_total_paid)
    reserve = indemnification.total_recommended_true_up_reserve

    # 1. OpenFAVR
    openfavr_total_employer = q_cent(favr_total_paid + favr_employer_fica + reserve)
    alt_openfavr = ProgramAlternative(
        name="OpenFAVR (Self-Administered)",
        annual_reimbursement_paid=favr_total_paid,
        annual_saas_fee=Decimal("0.00"),
        annual_employer_fica=favr_employer_fica,
        annual_true_up_reserve=reserve,
        total_employer_cost=openfavr_total_employer,
        estimated_employee_tax_drag=favr_emp_tax_drag,
        net_employee_benefit=q_cent(favr_total_paid - favr_emp_tax_drag),
        notes="Zero vendor fee; tax-free for compliant drivers; includes §2802 true-up reserve.",
    )

    # 2. Commercial FAVR SaaS
    saas_annual = q_cent(commercial_saas_monthly_per_driver * Decimal("12") * Decimal(len(employees)))
    commercial_total = q_cent(openfavr_total_employer + saas_annual)
    alt_commercial = ProgramAlternative(
        name=f"Commercial FAVR SaaS (${commercial_saas_monthly_per_driver}/driver/mo)",
        annual_reimbursement_paid=favr_total_paid,
        annual_saas_fee=saas_annual,
        annual_employer_fica=favr_employer_fica,
        annual_true_up_reserve=reserve,
        total_employer_cost=commercial_total,
        estimated_employee_tax_drag=favr_emp_tax_drag,
        net_employee_benefit=q_cent(favr_total_paid - favr_emp_tax_drag),
        notes="Equivalent tax mechanics plus commercial per-seat SaaS subscription cost.",
    )

    # 3. IRS Standard Mileage Rate (CPM)
    alt_irs_cpm = ProgramAlternative(
        name="IRS Standard Mileage Rate (CPM)",
        annual_reimbursement_paid=irs_cpm_total,
        annual_saas_fee=Decimal("0.00"),
        annual_employer_fica=Decimal("0.00"),
        annual_true_up_reserve=Decimal("0.00"),
        total_employer_cost=irs_cpm_total,
        estimated_employee_tax_drag=Decimal("0.00"),
        net_employee_benefit=irs_cpm_total,
        notes=f"Tax-free at IRS rate ({h1_rate:.3f} H1 / {h2_rate:.3f} H2); overpays high-mileage & underpays low-mileage CA drivers.",
    )

    # 4. Taxable Flat Car Allowance
    flat_fica = q_cent(flat_total_paid * EMPLOYER_FICA)
    flat_emp_tax = q_cent(flat_total_paid * EMPLOYEE_TAX_DRAG)
    flat_total_employer = q_cent(flat_total_paid + flat_fica + reserve)
    alt_flat = ProgramAlternative(
        name=f"Taxable Flat Allowance (${flat_allowance_monthly}/mo)",
        annual_reimbursement_paid=flat_total_paid,
        annual_saas_fee=Decimal("0.00"),
        annual_employer_fica=flat_fica,
        annual_true_up_reserve=reserve,
        total_employer_cost=flat_total_employer,
        estimated_employee_tax_drag=flat_emp_tax,
        net_employee_benefit=q_cent(flat_total_paid - flat_emp_tax),
        notes="Taxable W-2 wages; adds 7.65% employer FICA and ~30% employee tax drag.",
    )

    return ProgramComparisonReport(
        employee_count=len(employees),
        total_projected_business_miles=total_proj_miles,
        alternatives=[alt_openfavr, alt_commercial, alt_irs_cpm, alt_flat],
        per_driver_rows=per_driver_rows,
        savings_vs_flat_allowance=q_cent(flat_total_employer - openfavr_total_employer),
        savings_vs_commercial_saas=q_cent(commercial_total - openfavr_total_employer),
        savings_vs_irs_cpm=q_cent(irs_cpm_total - openfavr_total_employer),
    )

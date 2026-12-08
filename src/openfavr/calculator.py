"""FAVR fixed and variable rate calculation engine per IRS Rev. Proc. 2019-46 §6."""

from __future__ import annotations

import calendar
from datetime import date
from decimal import Decimal

from .data_loader import SnapshotStore
from .models import (
    DriverRate,
    Employee,
    FavrProgramConfig,
    Locality,
    RateBreakdown,
    StandardAutomobile,
    q_cent,
    q_four,
)


def resolve_standard_auto(program: FavrProgramConfig, store: SnapshotStore) -> StandardAutomobile:
    """Resolve the program's Standard Automobile from config or EPA snapshot."""
    if program.custom_standard_auto is not None:
        return program.custom_standard_auto
    return store.get_vehicle(program.standard_vehicle_id)


def resolve_residual_pct(program: FavrProgramConfig, store: SnapshotStore) -> tuple[Decimal, str]:
    """Resolve residual percentage using IRS Rev. Proc. 2019-46 §6.02(7) safe harbors."""
    if program.custom_residual_pct is not None:
        return program.custom_residual_pct, "custom_projected_residual"
    safe_harbor = store.get_safe_harbor_residual_pct(program.retention_years)
    if safe_harbor is not None:
        return safe_harbor, f"IRS Rev. Proc. 2019-46 §6.02(7) {program.retention_years}-yr safe harbor"
    # Conservative linear extrapolation past 4 years if user sets >4 year retention
    extra_years = max(0, program.retention_years - 4)
    extrapolated = max(Decimal("0.20"), Decimal("0.50") - Decimal("0.08") * Decimal(extra_years))
    return extrapolated, "extrapolated_beyond_irs_safe_harbor"


def compute_coverage_proration(employee: Employee, tax_year: int) -> tuple[int, int, Decimal]:
    """Compute (covered_days, days_in_year, proration_factor) within tax_year."""
    year_start = date(tax_year, 1, 1)
    year_end = date(tax_year, 12, 31)
    days_in_year = 366 if calendar.isleap(tax_year) else 365

    active_start = max(year_start, employee.hire_date)
    active_end = min(year_end, employee.termination_date) if employee.termination_date else year_end
    if active_end < active_start:
        return 0, days_in_year, Decimal("0.0000")
    covered_days = (active_end - active_start).days + 1
    proration_factor = q_four(Decimal(covered_days) / Decimal(days_in_year))
    return covered_days, days_in_year, proration_factor


def evaluate_standard_auto_ceiling(
    program: FavrProgramConfig,
    std_auto: StandardAutomobile,
    annual_sales_tax: Decimal,
    store: SnapshotStore,
) -> tuple[Decimal, Decimal, Decimal]:
    """Return (chosen_basis, local_invoice_plus_tax, statutory_upper_bound) per Rev. Proc. 2019-46 §6.02(6)."""
    retention = Decimal(max(1, program.retention_years))
    max_irs_cost = store.get_max_standard_auto_cost(program.tax_year)
    if std_auto.invoice_price is not None:
        invoice = q_cent(std_auto.invoice_price)
        local_total = q_cent(invoice + (q_cent(annual_sales_tax) * retention))
        local_95_cap = q_cent(local_total * Decimal("0.95"))
        statutory_bound = min(max_irs_cost, local_95_cap)
        chosen_basis = (
            q_cent(program.standard_auto_cost_override)
            if program.standard_auto_cost_override is not None
            else invoice
        )
    else:
        chosen_basis = (
            q_cent(program.standard_auto_cost_override)
            if program.standard_auto_cost_override is not None
            else q_cent(std_auto.msrp)
        )
        local_total = q_cent(chosen_basis + (q_cent(annual_sales_tax) * retention))
        statutory_bound = max_irs_cost
    return chosen_basis, local_total, statutory_bound


def calculate_driver_rate(
    program: FavrProgramConfig,
    employee: Employee,
    store: SnapshotStore,
) -> DriverRate:
    """Calculate localized fixed (residence) and variable (territory) FAVR rates."""
    std_auto = resolve_standard_auto(program, store)
    retention_int = max(1, program.retention_years)
    retention = Decimal(retention_int)
    raw_basis = (
        q_cent(program.standard_auto_cost_override)
        if program.standard_auto_cost_override is not None
        else q_cent(std_auto.invoice_price if std_auto.invoice_price is not None else std_auto.msrp)
    )
    annual_sales_tax_raw, annual_reg_prop, dmv_citation = store.get_dmv_and_tax(
        employee.residence.state,
        raw_basis,
        retention_int,
        zip_code=employee.residence.zip_code,
    )
    _, _, statutory_ceiling = evaluate_standard_auto_ceiling(
        program, std_auto, q_cent(annual_sales_tax_raw), store
    )
    std_cost = min(raw_basis, statutory_ceiling)
    residual_pct, residual_source = resolve_residual_pct(program, store)

    # Fixed costs anchored to employee's residence base locality
    annual_depreciation = q_cent((std_cost * (Decimal("1.00") - residual_pct)) / retention)
    annual_sales_tax, annual_reg_prop, dmv_citation = store.get_dmv_and_tax(
        employee.residence.state,
        std_cost,
        retention_int,
        zip_code=employee.residence.zip_code,
    )
    annual_sales_tax = q_cent(annual_sales_tax)
    annual_reg_prop = q_cent(annual_reg_prop)
    local_std_auto_cost = q_cent(raw_basis + (q_cent(annual_sales_tax_raw) * retention))

    annual_insurance_raw, ins_granularity, ins_uncertainty, ins_citations = (
        store.get_insurance_estimate_with_citations(
            employee.residence.city,
            employee.residence.state,
            std_auto.vehicle_class,
            employee.residence.zip_code,
        )
    )
    annual_insurance = q_cent(annual_insurance_raw)

    total_annual_fixed_cost = q_cent(
        annual_depreciation + annual_sales_tax + annual_reg_prop + annual_insurance
    )

    total_miles = employee.projected_total_annual_miles or program.projected_total_annual_miles
    biz_miles = employee.projected_annual_business_miles or program.projected_annual_business_miles
    if total_miles <= 0:
        raw_biz_use = Decimal("0.0000")
    else:
        raw_biz_use = q_four(Decimal(biz_miles) / Decimal(total_miles))

    max_biz_use = Decimal(str(store.irs_params["statutory_rules"]["max_business_use_pct"]))
    business_use_capped = raw_biz_use > max_biz_use
    effective_biz_use = min(max_biz_use, raw_biz_use)

    annual_fixed_payment = q_cent(total_annual_fixed_cost * effective_biz_use)
    monthly_fixed_payment = q_cent(annual_fixed_payment / Decimal("12"))
    covered_days, days_in_year, proration_factor = compute_coverage_proration(
        employee, program.tax_year
    )
    prorated_annual_fixed_payment = q_cent(annual_fixed_payment * proration_factor)

    # Variable costs anchored to employee's driving territory base locality
    fuel_price, fuel_unit = store.get_fuel_price(
        employee.driving_territory.state, std_auto.fuel_type
    )
    if std_auto.fuel_type == "electric":
        kwh_per_100 = std_auto.epa_kwh_per_100mi or Decimal("30.0")
        fuel_per_mile = q_four((fuel_price * kwh_per_100) / Decimal("100"))
    else:
        mpg = std_auto.epa_combined_mpg or Decimal("28.0")
        fuel_per_mile = q_four(fuel_price / mpg)

    maint_per_mile = q_four(
        store.get_maintenance_rate(employee.driving_territory.state, std_auto.vehicle_class)
    )
    variable_rate_per_mile = q_four(fuel_per_mile + maint_per_mile)

    # Full 100% ownership + operating benchmark at 15,000 mi/yr for AAA comparison
    full_cost_per_mile_15k = q_four(
        (total_annual_fixed_cost / Decimal("15000")) + variable_rate_per_mile
    )

    breakdown = RateBreakdown(
        standard_auto_cost=std_cost,
        local_standard_auto_cost=local_std_auto_cost,
        local_standard_auto_ceiling=statutory_ceiling,
        residual_pct=residual_pct,
        residual_source=residual_source,
        annual_depreciation=annual_depreciation,
        annual_sales_tax=annual_sales_tax,
        annual_registration_and_property_tax=annual_reg_prop,
        annual_insurance=annual_insurance,
        insurance_granularity=ins_granularity,
        insurance_uncertainty_pct=ins_uncertainty,
        insurance_serff_citations=ins_citations,
        dmv_citation=dmv_citation,
        total_annual_fixed_cost=total_annual_fixed_cost,
        raw_business_use_pct=raw_biz_use,
        effective_business_use_pct=effective_biz_use,
        business_use_capped=business_use_capped,
        annual_fixed_payment=annual_fixed_payment,
        monthly_fixed_payment=monthly_fixed_payment,
        prorated_annual_fixed_payment=prorated_annual_fixed_payment,
        fuel_price_used=fuel_price,
        fuel_unit=fuel_unit,
        fuel_per_mile=fuel_per_mile,
        maintenance_tires_per_mile=maint_per_mile,
        variable_rate_per_mile=variable_rate_per_mile,
        full_cost_per_mile_at_15k=full_cost_per_mile_15k,
    )
    return DriverRate(
        employee_id=employee.employee_id,
        employee_name=employee.name,
        residence=employee.residence,
        driving_territory=employee.driving_territory,
        covered_days=covered_days,
        days_in_year=days_in_year,
        proration_factor=proration_factor,
        breakdown=breakdown,
    )


def calculate_fleet_rates(
    program: FavrProgramConfig,
    employees: list[Employee],
    store: SnapshotStore,
) -> dict[str, DriverRate]:
    """Calculate localized rates for every employee in the roster."""
    return {
        emp.employee_id: calculate_driver_rate(program, emp, store)
        for emp in employees
    }


def calculate_national_benchmark_rate(
    program: FavrProgramConfig,
    store: SnapshotStore,
) -> RateBreakdown:
    """Compute national-average 15,000-mile benchmark rate for AAA comparison."""
    dummy = Employee(
        employee_id="__BENCHMARK__",
        name="National Benchmark",
        residence=Locality(city="National", state="NATIONAL"),
        driving_territory=Locality(city="National", state="NATIONAL"),
        hire_date=date(program.tax_year, 1, 1),
        projected_annual_business_miles=15000,
        projected_total_annual_miles=20000,
    )
    return calculate_driver_rate(program, dummy, store).breakdown

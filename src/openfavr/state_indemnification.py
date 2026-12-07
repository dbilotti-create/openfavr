"""Strict expense-indemnification state red-team simulator (CA Labor Code §2802 / PAGA)."""

from __future__ import annotations

import random
from decimal import Decimal

from .data_loader import SnapshotStore
from .models import (
    DriverRate,
    Employee,
    EmployeeIndemnificationRisk,
    FavrProgramConfig,
    ShortfallScenario,
    StateIndemnificationReport,
    q_cent,
)


ESCAPE_HATCH_CLAUSE = (
    "STRICT-STATE EXPENSE INDEMNIFICATION & ESCAPE-HATCH ADDENDUM (CA Labor Code §2802 / IL 820 ILCS 115/9.5): "
    "(1) Fixed payments shall NOT be withheld or penalized solely for low-mileage months caused by PTO, illness, "
    "or territory reassignment while the employee is required to maintain a business-ready vehicle. "
    "(2) OpenFAVR will reconcile actual documented expenses against FAVR payouts quarterly and issue an immediate "
    "tax-free true-up (up to substantiated actual business cost) whenever a shortfall occurs. "
    "(3) Employees have an explicit, non-retaliatory right to submit an Actual-Expense Shortfall Claim at any time "
    "with receipts/insurance declarations to receive 100% reimbursement of necessary business vehicle expenses."
)


def _percentile(sorted_vals: list[Decimal], pct: float) -> Decimal:
    if not sorted_vals:
        return Decimal("0.00")
    idx = min(len(sorted_vals) - 1, max(0, int(round((pct / 100.0) * (len(sorted_vals) - 1)))))
    return q_cent(sorted_vals[idx])


def simulate_state_indemnification(
    program: FavrProgramConfig,
    employees: list[Employee],
    rates: dict[str, DriverRate],
    store: SnapshotStore,
    seed: int = 2026,
    fuel_shock_pct: Decimal = Decimal("0.40"),
    insurance_shock_pct: Decimal = Decimal("0.25"),
    maintenance_shock_pct: Decimal = Decimal("0.15"),
) -> StateIndemnificationReport:
    """Red-team strict-state employees under cost shocks and Monte Carlo variance."""
    rng = random.Random(seed)
    emp_risks: list[EmployeeIndemnificationRisk] = []

    for emp in employees:
        # Check residence state first, then driving territory
        info = store.get_strict_indemnification_info(emp.residence.state)
        strict_state = emp.residence.state
        if info is None:
            info = store.get_strict_indemnification_info(emp.driving_territory.state)
            strict_state = emp.driving_territory.state
        if info is None:
            continue

        rate = rates[emp.employee_id]
        b = rate.breakdown
        miles = Decimal(emp.projected_annual_business_miles) * rate.proration_factor
        interest_rate = Decimal(str(info["statutory_interest_pct"]))

        baseline_payout = q_cent(
            b.prorated_annual_fixed_payment + (miles * b.variable_rate_per_mile)
        )
        # Under CA §2802, business-allocated fixed + variable operating cost is the indemnification floor
        fixed_alloc_factor = b.effective_business_use_pct * rate.proration_factor
        base_fixed_alloc = q_cent(b.total_annual_fixed_cost * fixed_alloc_factor)
        base_var_cost = q_cent(miles * b.variable_rate_per_mile)
        baseline_actual = q_cent(base_fixed_alloc + base_var_cost)

        def make_scenario(name: str, desc: str, actual_cost: Decimal, payout: Decimal) -> ShortfallScenario:
            shortfall = q_cent(max(Decimal("0.00"), actual_cost - payout))
            stat_interest = q_cent(shortfall * interest_rate)
            paga = (
                Decimal("2300.00")
                if (shortfall > Decimal("0.00") and strict_state == "CA")
                else Decimal("0.00")
            )
            return ShortfallScenario(
                scenario_name=name,
                description=desc,
                actual_annual_cost=q_cent(actual_cost),
                favr_annual_payout=q_cent(payout),
                shortfall=shortfall,
                statutory_interest=stat_interest,
                paga_exposure=paga,
                total_legal_exposure=q_cent(shortfall + stat_interest + paga),
            )

        # 1. Fuel spike
        fuel_spike_cost = base_fixed_alloc + (
            miles * ((b.fuel_per_mile * (Decimal("1.00") + fuel_shock_pct)) + b.maintenance_tires_per_mile)
        )
        sc_fuel = make_scenario(
            "fuel_spike_40pct",
            f"Fuel prices surge +{int(fuel_shock_pct * 100)}% before annual/quarterly rate refresh.",
            fuel_spike_cost,
            baseline_payout,
        )

        # 2. Insurance surge
        extra_ins = b.annual_insurance * insurance_shock_pct * fixed_alloc_factor
        sc_ins = make_scenario(
            "insurance_surge_25pct",
            f"Local auto insurance premiums rise +{int(insurance_shock_pct * 100)}% above NAIC/DOI baseline.",
            baseline_actual + extra_ins,
            baseline_payout,
        )

        # 3. Low-mileage PTO month (250 mi/mo) if a rigid program withholds monthly fixed payment
        pto_actual_month = q_cent(
            (base_fixed_alloc / Decimal("12")) + (Decimal("250") * b.variable_rate_per_mile)
        )
        pto_rigid_payout = q_cent(Decimal("250") * b.variable_rate_per_mile)
        sc_pto = make_scenario(
            "low_mileage_pto_month_cutoff",
            "Red-team test: 250-mile PTO month if fixed payment were wrongly withheld (<500 mi/mo cutoff).",
            pto_actual_month,
            pto_rigid_payout,
        )

        # 4. Combined shock
        combined_cost = (
            base_fixed_alloc
            + extra_ins
            + miles
            * (
                (b.fuel_per_mile * (Decimal("1.00") + fuel_shock_pct))
                + (b.maintenance_tires_per_mile * (Decimal("1.00") + maintenance_shock_pct))
            )
        )
        sc_combined = make_scenario(
            "combined_shock",
            (
                f"Combined +{int(fuel_shock_pct * 100)}% fuel, +{int(insurance_shock_pct * 100)}% insurance, "
                f"+{int(maintenance_shock_pct * 100)}% maintenance."
            ),
            combined_cost,
            baseline_payout,
        )

        scenarios = [sc_fuel, sc_ins, sc_pto, sc_combined]

        # Monte Carlo (1,000 trials) over public-data insurance uncertainty + fuel/maintenance volatility
        ins_sigma = float(b.insurance_uncertainty_pct)
        mc_shortfalls: list[Decimal] = []
        for _ in range(1000):
            f_mult = Decimal(str(max(0.75, rng.gauss(1.04, 0.18))))
            i_mult = Decimal(str(max(0.80, rng.gauss(1.05, ins_sigma))))
            m_mult = Decimal(str(max(0.85, rng.gauss(1.03, 0.08))))

            trial_fixed = (
                b.annual_depreciation
                + b.annual_sales_tax
                + b.annual_registration_and_property_tax
                + (b.annual_insurance * i_mult)
            ) * fixed_alloc_factor
            trial_var = miles * ((b.fuel_per_mile * f_mult) + (b.maintenance_tires_per_mile * m_mult))
            trial_shortfall = max(Decimal("0.00"), (trial_fixed + trial_var) - baseline_payout)
            mc_shortfalls.append(q_cent(trial_shortfall))

        mc_shortfalls.sort()
        p50 = _percentile(mc_shortfalls, 50)
        p95 = _percentile(mc_shortfalls, 95)
        p99 = _percentile(mc_shortfalls, 99)

        rec_reserve = q_cent(max(p95, sc_combined.shortfall))
        worst_legal = max((s.total_legal_exposure for s in scenarios), default=Decimal("0.00"))

        emp_risks.append(
            EmployeeIndemnificationRisk(
                employee_id=emp.employee_id,
                employee_name=emp.name,
                state=strict_state,
                statute=str(info["statute"]),
                baseline_favr_payout=baseline_payout,
                baseline_full_cost_estimate=baseline_actual,
                scenarios=scenarios,
                mc_p50_shortfall=p50,
                mc_p95_shortfall=p95,
                mc_p99_shortfall=p99,
                recommended_true_up_reserve=rec_reserve,
                worst_case_legal_exposure=worst_legal,
            )
        )

    total_reserve = q_cent(sum((e.recommended_true_up_reserve for e in emp_risks), Decimal("0.00")))
    total_worst = q_cent(sum((e.worst_case_legal_exposure for e in emp_risks), Decimal("0.00")))

    return StateIndemnificationReport(
        strict_state_employee_count=len(emp_risks),
        total_recommended_true_up_reserve=total_reserve,
        total_worst_case_legal_exposure=total_worst,
        employees=emp_risks,
        escape_hatch_policy_clause=ESCAPE_HATCH_CLAUSE,
    )

"""Closed-loop empirical Dec-Page insurance drift detector for strict indemnification states (v0.4.0)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from pydantic import BaseModel, Field

from .calculator import calculate_driver_rate
from .data_loader import SnapshotStore
from .ledger import FavrLedger
from .models import Employee, VehicleDeclaration, q_cent

STRICT_INDEMNIFICATION_STATES = frozenset(
    {"CA", "IL", "MA", "MN", "MT", "NH", "ND", "SD", "DC", "NY", "IA", "PA"}
)


class DriverDriftObservation(BaseModel):
    """Comparison of a driver's Dec-Page annualized premium against modeled OpenRatebook cost."""

    employee_id: str
    employee_name: str
    state: str
    zip_code: str
    is_strict_state: bool
    declaration_submitted_date: date
    empirical_annual_premium: Decimal
    modeled_annual_insurance: Decimal
    annual_gap: Decimal
    monthly_gap: Decimal
    drift_pct: Decimal
    exceeds_threshold: bool


class JurisdictionDriftSummary(BaseModel):
    """Per-state or per-ZIP empirical vs. modeled drift aggregation."""

    jurisdiction: str
    is_strict_state: bool
    driver_count: int
    flagged_count: int
    avg_drift_pct: Decimal
    total_monthly_gap: Decimal


class EmpiricalDriftReport(BaseModel):
    """Fleet-wide closed-loop insurance drift diagnostic against strict-state exposure."""

    as_of_date: date
    program_id: str
    drift_threshold_pct: Decimal
    evaluated_drivers: int
    flagged_driver_ids: list[str] = Field(default_factory=list)
    strict_state_flagged_ids: list[str] = Field(default_factory=list)
    total_annual_underpriced_gap: Decimal = Decimal("0.00")
    total_monthly_underpriced_gap: Decimal = Decimal("0.00")
    observations: list[DriverDriftObservation] = Field(default_factory=list)
    by_state: list[JurisdictionDriftSummary] = Field(default_factory=list)
    by_zip: list[JurisdictionDriftSummary] = Field(default_factory=list)
    recommendations: list[str] = Field(default_factory=list)


def _q4(val: Decimal) -> Decimal:
    return val.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def _latest_decl_with_premium(
    decls: list[VehicleDeclaration],
    as_of: date,
) -> VehicleDeclaration | None:
    candidates = [
        d
        for d in decls
        if d.submitted_date <= as_of and d.annualized_insurance_premium is not None
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda d: (d.coverage_start_date, d.submitted_date))
    return candidates[-1]


def evaluate_empirical_insurance_drift(
    ledger: FavrLedger,
    program_id: str,
    store: SnapshotStore,
    *,
    as_of_date: date | None = None,
    drift_threshold_pct: Decimal = Decimal("0.10"),
) -> EmpiricalDriftReport:
    """Compare empirical Dec-Page annualized premiums against OpenRatebook predictions."""
    ref_date = as_of_date or date.today()
    program = ledger.get_program(program_id)
    employees = ledger.list_employees()
    all_decls = ledger.list_declarations()
    decls_by_emp: dict[str, list[VehicleDeclaration]] = {}
    for d in all_decls:
        decls_by_emp.setdefault(d.employee_id, []).append(d)

    active_emps: list[Employee] = [
        e
        for e in employees
        if e.hire_date <= ref_date and (e.termination_date is None or e.termination_date >= ref_date)
    ]

    observations: list[DriverDriftObservation] = []
    flagged_ids: list[str] = []
    strict_flagged_ids: list[str] = []
    total_annual_gap = Decimal("0.00")

    state_buckets: dict[str, list[DriverDriftObservation]] = {}
    zip_buckets: dict[str, list[DriverDriftObservation]] = {}

    for emp in sorted(active_emps, key=lambda e: e.employee_id):
        latest_decl = _latest_decl_with_premium(decls_by_emp.get(emp.employee_id, []), ref_date)
        if latest_decl is None or latest_decl.annualized_insurance_premium is None:
            continue
        empirical = q_cent(latest_decl.annualized_insurance_premium)
        rate = calculate_driver_rate(program, emp, store)
        modeled = q_cent(rate.breakdown.annual_insurance)
        if modeled <= Decimal("0.00"):
            continue
        drift_pct = _q4((empirical - modeled) / modeled)
        annual_gap = max(Decimal("0.00"), q_cent(empirical - modeled))
        monthly_gap = q_cent(annual_gap / Decimal("12"))
        st = emp.residence.state.strip().upper()
        is_strict = st in STRICT_INDEMNIFICATION_STATES
        exceeds = drift_pct > drift_threshold_pct

        obs = DriverDriftObservation(
            employee_id=emp.employee_id,
            employee_name=emp.name,
            state=st,
            zip_code=emp.residence.zip_code,
            is_strict_state=is_strict,
            declaration_submitted_date=latest_decl.submitted_date,
            empirical_annual_premium=empirical,
            modeled_annual_insurance=modeled,
            annual_gap=annual_gap,
            monthly_gap=monthly_gap,
            drift_pct=drift_pct,
            exceeds_threshold=exceeds,
        )
        observations.append(obs)
        state_buckets.setdefault(st, []).append(obs)
        zip_buckets.setdefault(emp.residence.zip_code, []).append(obs)
        if exceeds:
            flagged_ids.append(emp.employee_id)
            total_annual_gap = q_cent(total_annual_gap + annual_gap)
            if is_strict:
                strict_flagged_ids.append(emp.employee_id)

    def _summarize(buckets: dict[str, list[DriverDriftObservation]], strict_lookup: bool) -> list[JurisdictionDriftSummary]:
        summaries: list[JurisdictionDriftSummary] = []
        for key in sorted(buckets):
            rows = buckets[key]
            avg_drift = _q4(sum((r.drift_pct for r in rows), Decimal("0")) / Decimal(len(rows)))
            gap_sum = q_cent(sum((r.monthly_gap for r in rows if r.exceeds_threshold), Decimal("0.00")))
            is_st = rows[0].is_strict_state if not strict_lookup else (key in STRICT_INDEMNIFICATION_STATES)
            summaries.append(
                JurisdictionDriftSummary(
                    jurisdiction=key,
                    is_strict_state=is_st,
                    driver_count=len(rows),
                    flagged_count=sum(1 for r in rows if r.exceeds_threshold),
                    avg_drift_pct=avg_drift,
                    total_monthly_gap=gap_sum,
                )
            )
        return summaries

    total_monthly_gap = q_cent(sum((o.monthly_gap for o in observations if o.exceeds_threshold), Decimal("0.00")))
    recommendations: list[str] = []
    if strict_flagged_ids:
        pct_disp = (drift_threshold_pct * Decimal("100")).quantize(Decimal("0.1"))
        recommendations.append(
            f"Strict-state under-pricing >{pct_disp}% detected for {len(strict_flagged_ids)} driver(s) "
            f"({', '.join(strict_flagged_ids)}; monthly exposure gap ${total_monthly_gap}). "
            "Trigger strict-state true-up / ratebook refresh before PAGA or §2802 liability accrues."
        )
    elif flagged_ids:
        recommendations.append(
            f"Non-strict-state Dec-Page premium drift exceeds threshold for {len(flagged_ids)} driver(s); "
            "review territory assumptions at next BLS CPI refresh."
        )

    return EmpiricalDriftReport(
        as_of_date=ref_date,
        program_id=program_id,
        drift_threshold_pct=drift_threshold_pct,
        evaluated_drivers=len(observations),
        flagged_driver_ids=flagged_ids,
        strict_state_flagged_ids=strict_flagged_ids,
        total_annual_underpriced_gap=total_annual_gap,
        total_monthly_underpriced_gap=total_monthly_gap,
        observations=observations,
        by_state=_summarize(state_buckets, strict_lookup=True),
        by_zip=_summarize(zip_buckets, strict_lookup=False),
        recommendations=recommendations,
    )

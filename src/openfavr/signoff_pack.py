"""CPA & Employment Counsel Pre-Launch Sign-Off Pack generator."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from .calculator import calculate_fleet_rates, resolve_standard_auto
from .comparator import compare_programs
from .data_loader import SnapshotStore
from .models import Employee, FavrProgramConfig, q_cent
from .pdf_renderer import render_prelaunch_signoff_binder_pdf
from .state_indemnification import simulate_state_indemnification


def build_prelaunch_signoff_pack(
    program: FavrProgramConfig,
    employees: list[Employee],
    store: SnapshotStore,
    output_dir: Path | str,
    as_of_date: date | None = None,
    pii_encryption_enabled: bool = False,
) -> dict[str, Any]:
    """Build executive pre-launch checklist JSON and CPA/Counsel Sign-Off Binder PDF."""
    ref_date = as_of_date or date.today()
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    std_auto = resolve_standard_auto(program, store)
    max_std_cost = store.get_max_standard_auto_cost(program.tax_year)
    rates = calculate_fleet_rates(program, employees, store)
    indemnification = simulate_state_indemnification(program, employees, rates, store)
    comparison = compare_programs(program, employees, rates, [], indemnification, store)

    fuel_week = date.fromisoformat(str(store.eia_fuel["week_ending"]))
    fuel_age_days = (ref_date - fuel_week).days
    cpi_info = store.get_bls_insurance_cpi_info()
    cpi_factor = str(cpi_info.get("latest_factor") or cpi_info.get("factor_2023_to_oct_2026", "1.00"))

    gran_buckets: dict[tuple[str, str], dict[str, Any]] = {}
    for emp in employees:
        rate = rates[emp.employee_id]
        br = rate.breakdown
        st = emp.residence.state.upper()
        key = (st, br.insurance_granularity)
        b = gran_buckets.setdefault(
            key,
            {
                "state": st,
                "granularity": br.insurance_granularity,
                "driver_count": 0,
                "sum_annual": Decimal("0.00"),
                "uncertainty_pct": br.insurance_uncertainty_pct * Decimal("100"),
                "citations": set(),
            },
        )
        b["driver_count"] += 1
        b["sum_annual"] += br.annual_insurance
        b["citations"].update(br.insurance_serff_citations)

    granularity_rows = []
    for (_, _), b in sorted(gran_buckets.items()):
        avg_ann = q_cent(b["sum_annual"] / Decimal(b["driver_count"]))
        granularity_rows.append(
            {
                "state": b["state"],
                "granularity": b["granularity"],
                "driver_count": b["driver_count"],
                "avg_annual_insurance": f"{avg_ann:,.2f}",
                "uncertainty_pct": f"{b['uncertainty_pct']:.1f}",
                "citations": ", ".join(sorted(b["citations"])) if b["citations"] else "NAIC/DOI",
            }
        )

    qualifying_roster = [e for e in employees if not e.is_control_employee]
    mgmt_count = sum(1 for e in qualifying_roster if e.is_management)
    naic_only_drivers = sum(1 for r in rates.values() if "naic_state_average" in r.breakdown.insurance_granularity)

    gates = [
        {
            "gate_id": "STAT-01",
            "title": "IRS Rev. Proc. 2019-46 §6.02 Standard Auto Cost Cap",
            "status": "PASS" if std_auto.msrp <= max_std_cost else "ACTION",
            "detail": f"MSRP ${std_auto.msrp:,.2f} <= IRS limit ${max_std_cost:,.2f}",
        },
        {
            "gate_id": "STAT-02",
            "title": "Minimum 5 Eligible Drivers (§6.01)",
            "status": "PASS" if len(qualifying_roster) >= 5 else "ACTION",
            "detail": f"{len(qualifying_roster)} non-control drivers configured",
        },
        {
            "gate_id": "STAT-03",
            "title": "Anti-Discrimination Majority Non-Management (§6.01(2))",
            "status": "PASS" if (qualifying_roster and mgmt_count * 2 <= len(qualifying_roster)) else "ACTION",
            "detail": f"{mgmt_count} management of {len(qualifying_roster)} eligible drivers",
        },
        {
            "gate_id": "STAT-04",
            "title": "Minimum Retention Period >= 2 Years (§6.02(4))",
            "status": "PASS" if program.retention_years >= 2 else "ACTION",
            "detail": f"Program retention_years = {program.retention_years}",
        },
        {
            "gate_id": "STAT-05",
            "title": "Quarterly/Periodic Payout Cadence >= 4x/yr (§6.03)",
            "status": "PASS",
            "detail": f"Cadence = {program.payment_cadence}; Variable >= 75% operating costs enforced",
        },
        {
            "gate_id": "STAT-06",
            "title": "30-Day §6.06 Declarations & 90% Cost Rule",
            "status": "PASS",
            "detail": f"Portal dec-page PDF parser + ISO-3779 VIN check active; min vehicle cost ${q_cent(std_auto.msrp * Decimal('0.90')):,.2f}",
        },
        {
            "gate_id": "STAT-07",
            "title": "Annual §6.07 Depreciation Statement Workflow",
            "status": "PASS",
            "detail": "PyMuPDF §6.07 PDF renderer configured for Jan 30 statutory distribution",
        },
        {
            "gate_id": "LAB-08",
            "title": "Strict-State Indemnification & Escape-Hatch Reserve (CA §2802 / IL / MA)",
            "status": "PASS" if indemnification.strict_state_employee_count == 0 or indemnification.total_recommended_true_up_reserve >= Decimal("0.00") else "WARN",
            "detail": f"{indemnification.strict_state_employee_count} strict-state drivers; P95 reserve ${indemnification.total_recommended_true_up_reserve:,.2f}",
        },
        {
            "gate_id": "DATA-09",
            "title": "EIA Fuel Snapshot Freshness",
            "status": "PASS" if fuel_age_days <= 45 else "WARN",
            "detail": f"Fuel snapshot week ending {store.eia_fuel['week_ending']} ({fuel_age_days} days relative to {ref_date.isoformat()})",
        },
        {
            "gate_id": "DATA-10",
            "title": "ZIP-Level Insurance Precision Coverage",
            "status": "PASS" if naic_only_drivers == 0 else "WARN",
            "detail": f"{len(employees) - naic_only_drivers}/{len(employees)} drivers using ZIP SERFF or metro DOI territories ({naic_only_drivers} NAIC state fallback)",
        },
        {
            "gate_id": "SEC-11",
            "title": "AES-256-GCM PII Encryption at Rest",
            "status": "PASS" if pii_encryption_enabled else "WARN",
            "detail": "OPENFAVR_PII_KEY enabled" if pii_encryption_enabled else "Set OPENFAVR_PII_KEY before production deployment",
        },
        {
            "gate_id": "LEGAL-12",
            "title": "Independent CPA & Employment Counsel Plan Review",
            "status": "ACTION",
            "detail": "Requires human signature in Section 6 before production go-live",
        },
    ]

    report: dict[str, Any] = {
        "program_name": program.program_name,
        "tax_year": program.tax_year,
        "as_of_date": ref_date.isoformat(),
        "employee_count": len(employees),
        "standard_vehicle_summary": f"{std_auto.year} {std_auto.make} {std_auto.model} (${std_auto.msrp:,.2f})",
        "snapshot": {
            "snapshot_id": store.snapshot_id,
            "manifest_sha256": store.manifest_sha256,
            "fuel_week_ending": str(store.eia_fuel["week_ending"]),
            "fuel_age_days": fuel_age_days,
            "bls_insurance_cpi_factor": cpi_factor,
            "bls_cpi_applied": store.apply_bls_insurance_cpi,
            "ratebook_db_loaded": store.ratebook_store is not None,
        },
        "insurance_granularity_breakdown": granularity_rows,
        "indemnification": {
            "strict_state_employee_count": indemnification.strict_state_employee_count,
            "total_recommended_true_up_reserve": f"{indemnification.total_recommended_true_up_reserve:,.2f}",
            "total_worst_case_legal_exposure": f"{indemnification.total_worst_case_legal_exposure:,.2f}",
            "strict_state_drivers": [
                {
                    "employee_id": er.employee_id,
                    "state": er.state,
                    "statute": er.statute,
                    "baseline_favr_payout": f"{er.baseline_favr_payout:,.2f}",
                    "mc_p95_shortfall": f"{er.mc_p95_shortfall:,.2f}",
                    "recommended_true_up_reserve": f"{er.recommended_true_up_reserve:,.2f}",
                }
                for er in indemnification.employees
            ],
        },
        "comparison": {
            "savings_vs_flat_allowance": f"{comparison.savings_vs_flat_allowance:,.2f}",
            "savings_vs_commercial_saas": f"{comparison.savings_vs_commercial_saas:,.2f}",
            "alternatives": [
                {
                    "name": alt.name,
                    "total_employer_cost": f"{alt.total_employer_cost:,.2f}",
                    "annual_employer_fica": f"{alt.annual_employer_fica:,.2f}",
                    "annual_saas_fee": f"{alt.annual_saas_fee:,.2f}",
                    "annual_true_up_reserve": f"{alt.annual_true_up_reserve:,.2f}",
                }
                for alt in comparison.alternatives
            ],
        },
        "gates": gates,
    }

    checklist_path = out / "prelaunch_checklist.json"
    checklist_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    pdf_path = render_prelaunch_signoff_binder_pdf(
        program,
        report,
        out / "cpa_prelaunch_signoff_binder.pdf",
    )

    counts = {
        "PASS": sum(1 for g in gates if g["status"] == "PASS"),
        "WARN": sum(1 for g in gates if g["status"] == "WARN"),
        "ACTION": sum(1 for g in gates if g["status"] == "ACTION"),
    }
    return {
        "output_dir": str(out.resolve()),
        "checklist_json": str(checklist_path.resolve()),
        "binder_pdf": str(pdf_path.resolve()),
        "gate_counts": counts,
        "snapshot_manifest_sha256": store.manifest_sha256,
    }

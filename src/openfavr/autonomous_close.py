"""Autonomous T-5d pre-close engine, exception-only close gate, and post-paycheck tie-out (Rung 2)."""

from __future__ import annotations

import calendar
import csv
import hashlib
import io
import uuid
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from .clocks import evaluate_compliance_clocks
from .drift import evaluate_empirical_insurance_drift
from .ledger import canonical_period_ym
from .models import q_cent
from .portal import FavrPortalService


def _prior_nudge_keys(svc: FavrPortalService, period_ym: str) -> set[tuple[str, str]]:
    seen: set[tuple[str, str]] = set()
    for run in svc.ledger.list_autonomous_close_runs(period_ym=period_ym):
        for n in run.get("nudges", []):
            eid = str(n.get("employee_id") or "")
            ntype = str(n.get("nudge_type") or "")
            if eid and ntype:
                seen.add((eid, ntype))
    return seen


def _parse_paycheck_payouts(payouts: str | list[dict[str, Any]]) -> dict[str, dict[str, Decimal]]:
    rows: list[dict[str, Any]]
    if isinstance(payouts, str):
        reader = csv.DictReader(io.StringIO(payouts.strip()))
        rows = [dict(r) for r in reader]
    else:
        rows = [dict(r) for r in payouts]

    by_emp: dict[str, dict[str, Decimal]] = {}
    for row in rows:
        eid = str(row.get("employee_id") or "").strip()
        if not eid:
            raise ValueError("Paycheck payout row missing required employee_id")
        if "paid_tax_free" in row or "paid_taxable" in row:
            tf = q_cent(Decimal(str(row.get("paid_tax_free") or "0.00")))
            tx = q_cent(Decimal(str(row.get("paid_taxable") or "0.00")))
            tot = q_cent(tf + tx)
        else:
            raw_tot = row.get("net_paid") if "net_paid" in row else row.get("total_paid")
            if raw_tot is None or str(raw_tot).strip() == "":
                raise ValueError(f"Paycheck payout row for '{eid}' missing net_paid / paid_tax_free columns")
            tot = q_cent(Decimal(str(raw_tot)))
            tf = tot
            tx = Decimal("0.00")
        if eid in by_emp:
            by_emp[eid] = {
                "paid_tax_free": q_cent(by_emp[eid]["paid_tax_free"] + tf),
                "paid_taxable": q_cent(by_emp[eid]["paid_taxable"] + tx),
                "actual_total": q_cent(by_emp[eid]["actual_total"] + tot),
            }
        else:
            by_emp[eid] = {"paid_tax_free": tf, "paid_taxable": tx, "actual_total": tot}
    return by_emp


def run_preclose_t5_dry_run(
    svc: FavrPortalService,
    token: str | None,
    period_ym: str,
    as_of_date: date | None = None,
    *,
    program_id: str = "MAIN",
    program_ids: list[str] | None = None,
    reserve_budget_usd: Decimal = Decimal("500.00"),
    drift_threshold_pct: Decimal = Decimal("0.10"),
    auto_heal_strict_state_floor: bool | None = True,
    base_url: str = "http://localhost:8000",
    email_sender: Any | None = None,
    slack_sender: Any | None = None,
    controller_emails: list[str] | None = None,
    driver_emails: dict[str, str] | None = None,
    actor_user_id: str | None = None,
    actor_role: str = "admin",
) -> dict[str, Any]:
    """Run T-5d pre-close dry-run, issue targeted non-spam nudges, and detect controller exceptions."""
    if token is not None or actor_user_id is None:
        principal = svc.auth.require_role(token, {"admin", "payroll"})
        eff_actor_id = principal.user_id
        eff_actor_role = principal.role
    else:
        eff_actor_id = actor_user_id
        eff_actor_role = actor_role

    cym = canonical_period_ym(period_ym)
    yr_s, mo_s = cym.split("-")
    yr, mo = int(yr_s), int(mo_s)
    month_start = date(yr, mo, 1)
    month_end = date(yr, mo, calendar.monthrange(yr, mo)[1])
    ref_date = as_of_date or min(date.today(), month_end)
    store = svc._store(program_id=program_id)

    preview = svc._preview_month_close_internal(
        program_id=program_id,
        period_ym=cym,
        auto_heal_strict_state_floor=auto_heal_strict_state_floor,
        program_ids=program_ids,
    )
    clocks = evaluate_compliance_clocks(svc.ledger, preview["program_ids"][0], ref_date, store)
    drift = evaluate_empirical_insurance_drift(
        svc.ledger,
        preview["program_ids"][0],
        store,
        as_of_date=ref_date,
        drift_threshold_pct=drift_threshold_pct,
    )

    employees = [
        e
        for e in svc.ledger.list_employees()
        if e.hire_date <= month_end and (e.termination_date is None or e.termination_date >= month_start)
    ]
    all_decls = svc.ledger.list_declarations()
    decls_by_emp: dict[str, list[Any]] = {}
    for d in all_decls:
        if d.submitted_date <= ref_date:
            decls_by_emp.setdefault(d.employee_id, []).append(d)

    period_trips = [t for t in svc.ledger.list_trips(tax_year=yr) if t.trip_date.strftime("%Y-%m") == cym]
    biz_miles_by_emp: dict[str, Decimal] = {}
    for t in period_trips:
        if t.classification == "business":
            biz_miles_by_emp[t.employee_id] = q_cent(biz_miles_by_emp.get(t.employee_id, Decimal("0.00")) + t.miles)

    users_by_emp = {
        str(u["employee_id"]): str(u["email"])
        for u in svc.auth.list_users()
        if u.get("employee_id") and u.get("active")
    }
    if driver_emails:
        users_by_emp.update(driver_emails)

    prior_nudges = _prior_nudge_keys(svc, cym)
    nudges_issued: list[dict[str, Any]] = []
    deduped_count = 0

    def _maybe_nudge(emp_id: str, emp_prog: str, nudge_type: str, action_type: str, reason: str) -> None:
        nonlocal deduped_count
        if (emp_id, nudge_type) in prior_nudges:
            deduped_count += 1
            return
        recipient = users_by_emp.get(emp_id)
        issued = svc._issue_action_link_for_actor(
            actor_user_id=eff_actor_id,
            actor_role=eff_actor_role,
            employee_id=emp_id,
            action_type=action_type,
            program_id=emp_prog,
            base_url=base_url,
            driver_email=recipient,
            email_sender=email_sender if recipient else None,
        )
        prior_nudges.add((emp_id, nudge_type))
        nudges_issued.append(
            {
                "employee_id": emp_id,
                "nudge_type": nudge_type,
                "action_type": action_type,
                "reason": reason,
                "action_token": issued["action_token"],
                "action_url": issued["action_url"],
                "emailed": issued["email_receipt"] is not None,
            }
        )

    for emp in sorted(employees, key=lambda e: e.employee_id):
        eid = emp.employee_id
        emp_decls = sorted(decls_by_emp.get(eid, []), key=lambda d: (d.coverage_start_date, d.submitted_date))
        latest_decl = emp_decls[-1] if emp_decls else None
        if latest_decl is None:
            _maybe_nudge(
                eid,
                emp.program_id or program_id,
                "missing_section_606_dec_page",
                "section_606_upload",
                "Missing §6.06 vehicle declaration & insurance declarations page.",
            )
        elif (
            latest_decl.policy_expiration_date is not None
            and latest_decl.policy_expiration_date <= ref_date + timedelta(days=15)
        ):
            _maybe_nudge(
                eid,
                emp.program_id or program_id,
                "expiring_insurance_dec_page",
                "section_606_upload",
                f"Insurance policy expires/expired on {latest_decl.policy_expiration_date.isoformat()}.",
            )

        if biz_miles_by_emp.get(eid, Decimal("0.00")) <= Decimal("0.00"):
            _maybe_nudge(
                eid,
                emp.program_id or program_id,
                "missing_period_mileage",
                "mileage_upload",
                f"No substantiated business mileage logged for {cym}.",
            )

    projected = preview["step3_projected_close"]
    projected_true_up = q_cent(Decimal(str(projected["total_true_up"])))
    reserve_cap = q_cent(reserve_budget_usd)
    combined_exposure = q_cent(projected_true_up + drift.total_monthly_underpriced_gap)

    exceptions: list[dict[str, Any]] = []
    if not projected["plan_compliant"]:
        exceptions.append(
            {
                "code": "PLAN_NONCOMPLIANT",
                "severity": "CRITICAL",
                "message": "IRS Rev. Proc. 2019-46 plan compliance failed in T-5d close dry-run.",
            }
        )
    pending_decls = int(preview["step2_pending_queue"]["pending_declarations_count"])
    if pending_decls > 0:
        exceptions.append(
            {
                "code": "PENDING_DEC_REVIEW",
                "severity": "WARNING",
                "count": pending_decls,
                "message": f"{pending_decls} insurance declaration(s) awaiting human review.",
            }
        )
    pending_claims = int(preview["step2_pending_queue"]["pending_claims_count"])
    if pending_claims > 0:
        exceptions.append(
            {
                "code": "PENDING_CLAIM_REVIEW",
                "severity": "WARNING",
                "count": pending_claims,
                "message": f"{pending_claims} §2802 shortfall claim(s) awaiting approval.",
            }
        )
    if drift.strict_state_flagged_ids:
        exceptions.append(
            {
                "code": "STRICT_STATE_DRIFT_OVER_THRESHOLD",
                "severity": "CRITICAL",
                "employee_ids": drift.strict_state_flagged_ids,
                "monthly_gap": str(drift.total_monthly_underpriced_gap),
                "message": (
                    f"Empirical Dec-Page premiums exceed OpenRatebook predictions by >{drift_threshold_pct * Decimal('100'):.1f}% "
                    f"in strict-state jurisdiction(s) for {', '.join(drift.strict_state_flagged_ids)}."
                ),
            }
        )
    if combined_exposure > reserve_cap:
        exceptions.append(
            {
                "code": "RESERVE_BUDGET_EXCEEDED",
                "severity": "CRITICAL",
                "combined_exposure": str(combined_exposure),
                "reserve_cap": str(reserve_cap),
                "message": f"Strict-state true-up + drift exposure (${combined_exposure}) exceeds reserve budget (${reserve_cap}).",
            }
        )

    auto_approved = len(exceptions) == 0
    status = "auto_approved" if auto_approved else "exception_required"

    controller_notified = False
    if not auto_approved:
        summary_lines = [
            f"OpenFAVR T-5d Pre-Close Exception Alert for {cym} ({ref_date.isoformat()})",
            *[f"- [{e['code']}] {e['message']}" for e in exceptions],
        ]
        summary_txt = "\n".join(summary_lines)
        if slack_sender is not None:
            slack_sender.send_message(summary_txt)
            controller_notified = True
        if email_sender is not None:
            recips = controller_emails or [
                u["email"] for u in svc.auth.list_users() if u["role"] in {"admin", "payroll"} and u["active"]
            ]
            for rc in recips:
                email_sender.send_email(rc, f"[OpenFAVR] Controller Exception Required for {cym}", summary_txt)
                controller_notified = True

    drift_dump = drift.model_dump(mode="json")
    run_id = f"ACRUN-{cym}-{ref_date.isoformat()}-{uuid.uuid4().hex[:8]}"
    persisted = svc.ledger.record_autonomous_close_run(
        run_id=run_id,
        period_ym=cym,
        stage="preclose_t5d",
        as_of_date=ref_date,
        status=status,
        auto_approved=auto_approved,
        exceptions=exceptions,
        nudges=nudges_issued,
        drift=drift_dump,
        true_up_total=projected_true_up,
        reserve_cap=reserve_cap,
        seal_sha256=str(projected["seal_sha256"]),
    )
    svc.auth.append_audit_event(
        eff_actor_id,
        eff_actor_role,
        "autonomous_preclose_evaluated",
        cym,
        {
            "run_id": run_id,
            "status": status,
            "auto_approved": auto_approved,
            "exceptions_count": len(exceptions),
            "nudges_issued": len(nudges_issued),
            "nudges_deduped": deduped_count,
            "strict_state_flagged": drift.strict_state_flagged_ids,
        },
    )
    return {
        **persisted,
        "preview_seal_sha256": str(projected["seal_sha256"]),
        "nudges_deduped": deduped_count,
        "controller_notified": controller_notified,
        "clocks_summary": {"critical_count": clocks.critical_count, "warning_count": clocks.warning_count},
        "preview": preview,
    }


def execute_exception_only_close(
    svc: FavrPortalService,
    token: str | None,
    period_ym: str,
    *,
    program_id: str = "MAIN",
    program_ids: list[str] | None = None,
    as_of_date: date | None = None,
    export_dir: Path | str = "build/portal_exports",
    reserve_budget_usd: Decimal = Decimal("500.00"),
    drift_threshold_pct: Decimal = Decimal("0.10"),
    auto_heal_strict_state_floor: bool | None = True,
    controller_override: bool = False,
    email_sender: Any | None = None,
    slack_sender: Any | None = None,
) -> dict[str, Any]:
    """Seal month automatically when zero exceptions exist, or halt for controller sign-off."""
    principal = svc.auth.require_role(token, {"admin", "payroll"})
    cym = canonical_period_ym(period_ym)
    preclose = run_preclose_t5_dry_run(
        svc,
        token,
        cym,
        as_of_date=as_of_date,
        program_id=program_id,
        program_ids=program_ids,
        reserve_budget_usd=reserve_budget_usd,
        drift_threshold_pct=drift_threshold_pct,
        auto_heal_strict_state_floor=auto_heal_strict_state_floor,
        email_sender=email_sender,
        slack_sender=slack_sender,
    )
    if preclose["exceptions"] and not controller_override:
        return {
            "sealed": False,
            "status": "exception_required",
            "controller_override": False,
            "exceptions": preclose["exceptions"],
            "preclose": preclose,
        }

    close_res = svc.admin_close_month_and_export(
        token,
        program_id=program_id,
        period_ym=cym,
        export_dir=export_dir,
        auto_heal_strict_state_floor=auto_heal_strict_state_floor,
        expected_seal_sha256=preclose["preview_seal_sha256"],
        program_ids=program_ids,
    )
    seal = str(close_res["close"]["seal_sha256"])
    gate_run_id = f"ACGATE-{cym}-{uuid.uuid4().hex[:8]}"
    svc.ledger.record_autonomous_close_run(
        run_id=gate_run_id,
        period_ym=cym,
        stage="close_gate",
        as_of_date=date.fromisoformat(preclose["as_of_date"]),
        status="sealed",
        auto_approved=bool(preclose["auto_approved"]),
        exceptions=preclose["exceptions"],
        nudges=[],
        drift=preclose["drift"],
        true_up_total=Decimal(str(close_res["close"]["total_true_up"])),
        reserve_cap=q_cent(reserve_budget_usd),
        seal_sha256=seal,
    )
    svc.auth.append_audit_event(
        principal.user_id,
        principal.role,
        "autonomous_close_sealed",
        cym,
        {"gate_run_id": gate_run_id, "controller_override": controller_override, "seal_sha256": seal},
    )
    return {
        "sealed": True,
        "status": "sealed",
        "gate_run_id": gate_run_id,
        "controller_override": controller_override,
        "preclose": preclose,
        "close_result": close_res,
    }


def reconcile_post_paycheck_batch(
    svc: FavrPortalService,
    token: str | None,
    period_ym: str,
    provider: str,
    payouts: str | list[dict[str, Any]],
    *,
    batch_ref: str = "",
) -> dict[str, Any]:
    """Tie out post-paycheck payroll disbursement totals against sealed `period_line_items`."""
    principal = svc.auth.require_role(token, {"admin", "payroll", "auditor"})
    cym = canonical_period_ym(period_ym)
    items = svc.ledger.list_period_line_items(cym)
    if not items:
        raise ValueError(f"Period {cym} has no sealed period_line_items; close month before reconciling paychecks.")

    parsed = _parse_paycheck_payouts(payouts)
    expected_by_emp: dict[str, dict[str, Decimal]] = {}
    for row in items:
        tf = q_cent(Decimal(str(row["tax_free_reimbursement"])))
        tx = q_cent(Decimal(str(row["taxable_high_mileage_wages"])) + Decimal(str(row["taxable_noncompliant_excess"])))
        expected_by_emp[str(row["employee_id"])] = {
            "expected_tax_free": tf,
            "expected_taxable": tx,
            "expected_total": q_cent(tf + tx),
        }

    all_ids = sorted(set(expected_by_emp) | set(parsed))
    employee_deltas: list[dict[str, Any]] = []
    suggested_adjustments: list[dict[str, Any]] = []
    expected_total = Decimal("0.00")
    actual_total = Decimal("0.00")

    for eid in all_ids:
        exp = expected_by_emp.get(
            eid,
            {"expected_tax_free": Decimal("0.00"), "expected_taxable": Decimal("0.00"), "expected_total": Decimal("0.00")},
        )
        act = parsed.get(
            eid,
            {"paid_tax_free": Decimal("0.00"), "paid_taxable": Decimal("0.00"), "actual_total": Decimal("0.00")},
        )
        exp_tot = exp["expected_total"]
        act_tot = act["actual_total"]
        delta = q_cent(act_tot - exp_tot)
        expected_total = q_cent(expected_total + exp_tot)
        actual_total = q_cent(actual_total + act_tot)
        entry = {
            "employee_id": eid,
            "expected_tax_free": str(exp["expected_tax_free"]),
            "expected_taxable": str(exp["expected_taxable"]),
            "expected_total": str(exp_tot),
            "paid_tax_free": str(act["paid_tax_free"]),
            "paid_taxable": str(act["paid_taxable"]),
            "actual_total": str(act_tot),
            "net_delta": str(delta),
            "matched": delta == Decimal("0.00"),
            "in_sealed_close": eid in expected_by_emp,
            "in_paycheck_batch": eid in parsed,
        }
        employee_deltas.append(entry)
        if delta != Decimal("0.00"):
            suggested_adjustments.append(
                {
                    "employee_id": eid,
                    "original_closed_period_ym": cym,
                    "adjustment_type": "paycheck_reconciliation_delta",
                    "tax_free_delta": str(q_cent(exp["expected_tax_free"] - act["paid_tax_free"])),
                    "taxable_delta": str(q_cent(exp["expected_taxable"] - act["paid_taxable"])),
                    "true_up_delta": "0.00",
                    "reason": f"Post-paycheck batch variance (${delta}) for {provider} {batch_ref or cym}",
                }
            )

    net_delta = q_cent(actual_total - expected_total)
    all_matched = all(d["matched"] for d in employee_deltas)
    status = "matched" if all_matched else "variance_detected"
    clean_ref = batch_ref.strip() or hashlib.sha256(f"{cym}:{provider}:{actual_total}".encode("utf-8")).hexdigest()[:10]
    recon_id = f"RECON-{cym}-{provider.upper()}-{uuid.uuid4().hex[:8]}"

    persisted = svc.ledger.record_paycheck_reconciliation(
        recon_id=recon_id,
        period_ym=cym,
        provider=provider.strip().lower(),
        batch_ref=clean_ref,
        status=status,
        expected_total=expected_total,
        actual_total=actual_total,
        net_delta=net_delta,
        employee_deltas=employee_deltas,
    )
    svc.auth.append_audit_event(
        principal.user_id,
        principal.role,
        "paycheck_batch_reconciled",
        recon_id,
        {
            "period_ym": cym,
            "provider": provider.strip().lower(),
            "status": status,
            "expected_total": str(expected_total),
            "actual_total": str(actual_total),
            "net_delta": str(net_delta),
        },
    )
    return {**persisted, "suggested_adjustments": suggested_adjustments}

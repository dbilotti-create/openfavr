"""Automated 30/60-day IRS compliance clocks, insurance expiry alerts, and Slack/Email dispatchers."""

from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from .auth import AuthStore
from .calculator import compute_coverage_proration
from .data_loader import SnapshotStore
from .ledger import FavrLedger


class ComplianceAlert(BaseModel):
    """Single actionable compliance deadline or cliff warning."""

    alert_id: str
    category: str
    severity: Literal["INFO", "WARNING", "CRITICAL"]
    employee_id: str | None = None
    citation: str
    due_date: date | None = None
    days_remaining: int | None = None
    message: str


class ClockSweepReport(BaseModel):
    """Fleet-wide snapshot of upcoming and overdue statutory deadlines."""

    as_of_date: date
    program_id: str
    active_employee_count: int
    critical_count: int
    warning_count: int
    alerts: list[ComplianceAlert] = Field(default_factory=list)


def evaluate_compliance_clocks(
    ledger: FavrLedger,
    program_id: str,
    as_of_date: date,
    store: SnapshotStore,
) -> ClockSweepReport:
    """Scan ledger state as of `as_of_date` and emit 30/60-day, insurance, and cliff alerts."""
    program = ledger.get_program(program_id)
    employees = ledger.list_employees()
    all_decls = ledger.list_declarations()
    all_events = ledger.list_events()
    year_trips = ledger.list_trips(tax_year=as_of_date.year)
    rules = store.irs_params["statutory_rules"]
    deadline_days = int(rules["declaration_deadline_days"])
    min_employees = int(rules["min_employees"])

    active_emps = [
        e for e in employees
        if e.hire_date <= as_of_date and (e.termination_date is None or e.termination_date >= as_of_date)
    ]

    decls_by_emp: dict[str, list[Any]] = {}
    for d in all_decls:
        if d.submitted_date <= as_of_date:
            decls_by_emp.setdefault(d.employee_id, []).append(d)

    events_by_emp: dict[str, list[dict[str, Any]]] = {}
    for ev in all_events:
        if ev["effective_date"] <= as_of_date:
            events_by_emp.setdefault(ev["employee_id"], []).append(ev)

    trips_by_emp: dict[str, list[Any]] = {}
    for t in year_trips:
        if t.trip_date <= as_of_date:
            trips_by_emp.setdefault(t.employee_id, []).append(t)

    alerts: list[ComplianceAlert] = []

    # 1. Plan-level 5-driver floor buffer check (IRS-6.01-MIN-EMPLOYEES)
    if len(active_emps) < min_employees:
        alerts.append(
            ComplianceAlert(
                alert_id=f"PLAN-MIN-EMP-{as_of_date.isoformat()}",
                category="plan_min_employees",
                severity="CRITICAL",
                citation="Rev. Proc. 2019-46 §6.01 & §6.05(1)",
                message=f"Active driver count ({len(active_emps)}) is below statutory minimum {min_employees}; plan disqualified.",
            )
        )
    elif len(active_emps) <= min_employees + 1:
        alerts.append(
            ComplianceAlert(
                alert_id=f"PLAN-FLOOR-BUFFER-{as_of_date.isoformat()}",
                category="plan_min_employees",
                severity="CRITICAL",
                citation="Rev. Proc. 2019-46 §6.01 & §6.05(1)",
                message=f"Active driver count is {len(active_emps)} (within {len(active_emps) - min_employees + 1} departure of 5-driver floor).",
            )
        )

    for emp in active_emps:
        eid = emp.employee_id
        emp_decls = decls_by_emp.get(eid, [])
        emp_events = events_by_emp.get(eid, [])
        emp_trips = trips_by_emp.get(eid, [])

        # 2. §6.06 30-Day Declaration Clock (hire / Jan 1 / vehicle_swap)
        swaps = [ev["effective_date"] for ev in emp_events if ev["event_type"] == "vehicle_swap"]
        latest_swap = max(swaps) if swaps else None
        if latest_swap is not None:
            has_post_swap = any(d.coverage_start_date >= latest_swap or d.submitted_date >= latest_swap for d in emp_decls)
            if not has_post_swap:
                elapsed = (as_of_date - latest_swap).days
                due = latest_swap + timedelta(days=deadline_days)
                rem = (due - as_of_date).days
                if elapsed >= 15:
                    alerts.append(
                        ComplianceAlert(
                            alert_id=f"DECL-SWAP-{eid}-{latest_swap.isoformat()}",
                            category="section_606_clock",
                            severity="CRITICAL" if elapsed >= 25 else "WARNING",
                            employee_id=eid,
                            citation="Rev. Proc. 2019-46 §6.06(1)",
                            due_date=due,
                            days_remaining=rem,
                            message=f"{emp.name} swapped vehicles on {latest_swap} and has not filed §6.06 declaration ({elapsed}d elapsed, {rem}d remaining).",
                        )
                    )
        else:
            jan1 = date(as_of_date.year, 1, 1)
            if emp.hire_date < jan1:
                has_yr = any(d.coverage_start_date.year == as_of_date.year for d in emp_decls)
                trigger = jan1
            else:
                has_yr = any(d.declaration_type == "initial" for d in emp_decls)
                trigger = emp.hire_date
            if not has_yr:
                elapsed = (as_of_date - trigger).days
                due = trigger + timedelta(days=deadline_days)
                rem = (due - as_of_date).days
                if elapsed >= 15:
                    alerts.append(
                        ComplianceAlert(
                            alert_id=f"DECL-606-{eid}-{trigger.isoformat()}",
                            category="section_606_clock",
                            severity="CRITICAL" if elapsed >= 25 else "WARNING",
                            employee_id=eid,
                            citation="Rev. Proc. 2019-46 §6.06",
                            due_date=due,
                            days_remaining=rem,
                            message=f"{emp.name} missing §6.06 vehicle declaration since {trigger} ({elapsed}d elapsed, {rem}d remaining).",
                        )
                    )

        # 3. 6-Month Insurance Policy Expiration Clock
        if emp_decls:
            latest_d = emp_decls[-1]
            if latest_d.policy_expiration_date is not None:
                rem_ins = (latest_d.policy_expiration_date - as_of_date).days
                if rem_ins < 0:
                    alerts.append(
                        ComplianceAlert(
                            alert_id=f"INS-LAPSE-{eid}",
                            category="insurance_expiration",
                            severity="CRITICAL",
                            employee_id=eid,
                            citation="Rev. Proc. 2019-46 §6.05(5)",
                            due_date=latest_d.policy_expiration_date,
                            days_remaining=rem_ins,
                            message=f"{emp.name} auto insurance policy expired on {latest_d.policy_expiration_date} ({abs(rem_ins)}d overdue).",
                        )
                    )
                elif rem_ins <= 30:
                    alerts.append(
                        ComplianceAlert(
                            alert_id=f"INS-EXP-{eid}",
                            category="insurance_expiration",
                            severity="CRITICAL" if rem_ins <= 7 else "WARNING",
                            employee_id=eid,
                            citation="Rev. Proc. 2019-46 §6.05(5)",
                            due_date=latest_d.policy_expiration_date,
                            days_remaining=rem_ins,
                            message=f"{emp.name} auto insurance expires on {latest_d.policy_expiration_date} ({rem_ins}d remaining).",
                        )
                    )

        # 4. 60-Day Mileage Substantiation Clock (Treas. Reg. §1.62-2)
        cov_start = max(date(as_of_date.year, 1, 1), emp.hire_date)
        days_employed_yr = (as_of_date - cov_start).days
        if days_employed_yr >= 45:
            last_trip_date = max((t.trip_date for t in emp_trips), default=cov_start)
            days_since = (as_of_date - last_trip_date).days
            if days_since >= 45:
                due_60 = last_trip_date + timedelta(days=60)
                alerts.append(
                    ComplianceAlert(
                        alert_id=f"LOG-60D-{eid}",
                        category="mileage_60_day_clock",
                        severity="CRITICAL" if days_since >= 60 else "WARNING",
                        employee_id=eid,
                        citation="Treas. Reg. §1.62-2(g)(2)(i)",
                        due_date=due_60,
                        days_remaining=60 - days_since,
                        message=f"{emp.name} has no logged business trips in {days_since} days (60-day accountable plan safe harbor).",
                    )
                )

        # 5. Mid-year 5,000-mile / 80% cliff pacing alert
        if as_of_date >= date(as_of_date.year, 3, 1):
            _, days_in_yr, proration = compute_coverage_proration(emp, as_of_date.year)
            req_yr = max(
                Decimal(str(rules["min_annual_business_miles"])),
                Decimal(str(rules["min_program_mileage_pct"])) * Decimal(program.projected_annual_business_miles),
            ) * proration
            ytd_miles = sum((t.miles for t in emp_trips if t.classification == "business"), Decimal("0.00"))
            elapsed_cov = max(1, (as_of_date - cov_start).days + 1)
            total_cov_days = max(1, int(Decimal(days_in_yr) * proration))
            projected = ytd_miles * (Decimal(total_cov_days) / Decimal(elapsed_cov))
            if projected < req_yr:
                alerts.append(
                    ComplianceAlert(
                        alert_id=f"MILE-PACE-{eid}",
                        category="annual_mileage_pacing",
                        severity="WARNING",
                        employee_id=eid,
                        citation="Rev. Proc. 2019-46 §6.05(6)",
                        message=(
                            f"{emp.name} pacing at {projected:.0f} mi/yr vs required {req_yr:.0f} mi/yr "
                            f"(YTD {ytd_miles:.0f} mi)."
                        ),
                    )
                )

    crit = sum(1 for a in alerts if a.severity == "CRITICAL")
    warn = sum(1 for a in alerts if a.severity == "WARNING")
    return ClockSweepReport(
        as_of_date=as_of_date,
        program_id=program_id,
        active_employee_count=len(active_emps),
        critical_count=crit,
        warning_count=warn,
        alerts=alerts,
    )


def format_slack_webhook_payload(report: ClockSweepReport) -> dict[str, Any]:
    """Format a ClockSweepReport as a Slack Block Kit webhook payload."""
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": f"OpenFAVR Compliance Clocks ({report.as_of_date.isoformat()})",
            },
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    f"*Program:* `{report.program_id}` | *Active Drivers:* {report.active_employee_count} | "
                    f"*Critical:* {report.critical_count} | *Warnings:* {report.warning_count}"
                ),
            },
        },
    ]
    for alert in report.alerts[:20]:
        icon = ":rotating_light:" if alert.severity == "CRITICAL" else ":warning:"
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"{icon} *[{alert.severity}]* `{alert.employee_id or 'PLAN'}` ({alert.citation}): {alert.message}",
                },
            }
        )
    return {"text": f"OpenFAVR Clocks: {report.critical_count} critical, {report.warning_count} warnings", "blocks": blocks}


def format_email_digest(report: ClockSweepReport) -> str:
    """Format a plain-text / Markdown compliance email digest for admins."""
    lines = [
        f"OpenFAVR Compliance Clock Digest - {report.as_of_date.isoformat()}",
        f"Program: {report.program_id} | Active Drivers: {report.active_employee_count}",
        f"Critical: {report.critical_count} | Warnings: {report.warning_count}",
        "",
    ]
    for sev in ("CRITICAL", "WARNING", "INFO"):
        subset = [a for a in report.alerts if a.severity == sev]
        if subset:
            lines.append(f"=== {sev} ({len(subset)}) ===")
            for a in subset:
                lines.append(f"- [{a.employee_id or 'PLAN'}] ({a.citation}) {a.message}")
            lines.append("")
    return "\n".join(lines)


def dispatch_alerts(
    report: ClockSweepReport,
    auth_store: AuthStore | None = None,
    actor_user_id: str = "system",
    sink_path: Path | str | None = None,
    email_sender: Any | None = None,
    admin_emails: list[str] | None = None,
    slack_sender: Any | None = None,
) -> dict[str, Any]:
    """Build Slack + Email payloads, optionally dispatch live/dry-run alerts, and log to audit chain."""
    slack_payload = format_slack_webhook_payload(report)
    email_digest = format_email_digest(report)
    deliveries: list[dict[str, Any]] = []

    if slack_sender is not None:
        deliveries.append(slack_sender.send_webhook(slack_payload))
    if email_sender is not None and admin_emails:
        subj = f"[OpenFAVR] {report.critical_count} Critical / {report.warning_count} Warning Compliance Alerts ({report.as_of_date.isoformat()})"
        for addr in admin_emails:
            deliveries.append(email_sender.send_email(addr, subj, email_digest))

    out_payload = {
        "as_of_date": report.as_of_date.isoformat(),
        "critical_count": report.critical_count,
        "warning_count": report.warning_count,
        "slack": slack_payload,
        "email_digest": email_digest,
        "deliveries": deliveries,
    }
    if sink_path is not None:
        p = Path(sink_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(out_payload, indent=2) + "\n", encoding="utf-8")
    if auth_store is not None:
        auth_store.append_audit_event(
            actor_user_id=actor_user_id,
            actor_role="admin",
            action="alert_dispatched",
            target_id=report.program_id,
            payload={
                "as_of_date": report.as_of_date.isoformat(),
                "critical_count": report.critical_count,
                "warning_count": report.warning_count,
                "deliveries_count": len(deliveries),
            },
        )
    return out_payload

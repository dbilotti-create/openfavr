"""Idempotent, out-of-order-safe HRIS/Payroll webhook ingestion for OpenFAVR."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import date, datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field

from .auth import AuthStore
from .ledger import FavrLedger
from .models import Employee, Locality

HrisProvider = Literal["gusto", "rippling", "adp", "bamboohr", "workday", "custom"]
HrisEventType = Literal["hire", "termination", "rehire", "address_changed", "vehicle_swapped"]

_EVENT_ORDER: dict[str, int] = {
    "hire": 1,
    "rehire": 2,
    "address_changed": 3,
    "vehicle_swapped": 4,
    "termination": 5,
}


class HrisWebhookEvent(BaseModel):
    """Normalized HRIS lifecycle webhook event supporting idempotent commutative replay."""

    delivery_id: str
    provider: HrisProvider = "custom"
    event_type: HrisEventType
    employee_id: str
    effective_date: date
    payload: dict[str, Any] = Field(default_factory=dict)


def canonical_webhook_payload_sha256(event: HrisWebhookEvent) -> str:
    """Compute a deterministic SHA-256 digest over semantic webhook event fields."""
    canonical = {
        "provider": event.provider,
        "event_type": event.event_type,
        "employee_id": event.employee_id,
        "effective_date": event.effective_date.isoformat(),
        "payload": event.payload,
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def sign_hris_webhook(raw_body: bytes, secret: str) -> str:
    """Return hex HMAC-SHA256 signature (`sha256=<hex>`) for an HRIS webhook body."""
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_hris_webhook_signature(raw_body: bytes, signature: str | None, secret: str) -> bool:
    """Constant-time verification of `sha256=<hex>` or raw hex HMAC-SHA256 webhook signature."""
    if not signature or not secret:
        return False
    expected_hex = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    supplied = signature.strip()
    if supplied.lower().startswith("sha256="):
        supplied = supplied[7:].strip()
    return hmac.compare_digest(supplied.lower(), expected_hex.lower())


def _materialize_employee_from_events(
    employee_id: str,
    ordered_events: list[dict[str, Any]],
    *,
    existing_emp: Employee | None = None,
    default_program_id: str = "MAIN",
) -> tuple[Employee | None, list[tuple[str, str, date, str, dict[str, Any]]]]:
    """Replay sorted HRIS webhook events into canonical Employee state + ledger employee_events."""
    base_hire: date | None = existing_emp.hire_date if existing_emp else None
    name: str = existing_emp.name if existing_emp else f"Employee {employee_id}"
    residence: Locality = existing_emp.residence if existing_emp else Locality(city="Austin", state="TX")
    territory: Locality = existing_emp.driving_territory if existing_emp else residence
    termination_date: date | None = existing_emp.termination_date if existing_emp else None
    is_control: bool = existing_emp.is_control_employee if existing_emp else False
    is_mgmt: bool = existing_emp.is_management if existing_emp else False
    proj_bus: int = existing_emp.projected_annual_business_miles if existing_emp else 15000
    proj_tot: int = existing_emp.projected_total_annual_miles if existing_emp else 20000
    department: str = existing_emp.department if existing_emp else ""
    cost_center: str = existing_emp.cost_center if existing_emp else ""
    program_id: str = existing_emp.program_id if existing_emp else default_program_id

    saw_hire_like = existing_emp is not None
    ledger_events: list[tuple[str, str, date, str, dict[str, Any]]] = []

    for row in ordered_events:
        ev_type = str(row["event_type"])
        eff_dt = date.fromisoformat(str(row["effective_date"]))
        payload = dict(row["payload"])
        delivery_id = str(row["delivery_id"])
        provider = str(row["provider"])
        ledger_eid = f"hris:{provider}:{delivery_id}"

        if ev_type == "hire":
            saw_hire_like = True
            base_hire = date.fromisoformat(str(payload.get("hire_date") or eff_dt.isoformat()))
            name = str(payload.get("name") or name)
            if payload.get("residence"):
                residence = Locality(**payload["residence"])
                territory = Locality(**payload.get("driving_territory", payload["residence"]))
            elif payload.get("driving_territory"):
                territory = Locality(**payload["driving_territory"])
            if "is_control_employee" in payload:
                is_control = bool(payload["is_control_employee"])
            if "is_management" in payload:
                is_mgmt = bool(payload["is_management"])
            if "projected_annual_business_miles" in payload:
                proj_bus = int(payload["projected_annual_business_miles"])
            if "projected_total_annual_miles" in payload:
                proj_tot = int(payload["projected_total_annual_miles"])
            if "department" in payload:
                department = str(payload["department"])
            if "cost_center" in payload:
                cost_center = str(payload["cost_center"])
            if "program_id" in payload:
                program_id = str(payload["program_id"])
            termination_date = None

        elif ev_type == "rehire":
            saw_hire_like = True
            new_hire = date.fromisoformat(str(payload.get("hire_date") or eff_dt.isoformat()))
            if base_hire is None:
                base_hire = new_hire
            termination_date = None
            if payload.get("residence"):
                residence = Locality(**payload["residence"])
                territory = Locality(**payload.get("driving_territory", payload["residence"]))
            if "program_id" in payload:
                program_id = str(payload["program_id"])
            ledger_events.append(
                (
                    ledger_eid,
                    employee_id,
                    eff_dt,
                    "rehire",
                    {"hire_date": new_hire.isoformat(), **payload},
                )
            )

        elif ev_type == "termination":
            term_dt = date.fromisoformat(str(payload.get("termination_date") or eff_dt.isoformat()))
            termination_date = term_dt
            ledger_events.append(
                (
                    ledger_eid,
                    employee_id,
                    eff_dt,
                    "termination",
                    {"termination_date": term_dt.isoformat(), **payload},
                )
            )

        elif ev_type == "address_changed":
            move_payload: dict[str, Any] = {}
            next_res = residence
            next_terr = territory
            if payload.get("residence"):
                next_res = Locality(**payload["residence"])
                move_payload["residence"] = next_res.model_dump()
            if payload.get("driving_territory"):
                next_terr = Locality(**payload["driving_territory"])
                move_payload["driving_territory"] = next_terr.model_dump()
            elif "residence" in move_payload:
                next_terr = next_res
                move_payload["driving_territory"] = next_terr.model_dump()
            ledger_events.append((ledger_eid, employee_id, eff_dt, "locality_move", move_payload))

        elif ev_type == "vehicle_swapped":
            ledger_events.append((ledger_eid, employee_id, eff_dt, "vehicle_swap", payload))

    if not saw_hire_like or base_hire is None:
        return None, ledger_events

    emp = Employee(
        employee_id=employee_id,
        name=name,
        residence=residence,
        driving_territory=territory,
        hire_date=base_hire,
        termination_date=None,
        is_control_employee=is_control,
        is_management=is_mgmt,
        projected_annual_business_miles=proj_bus,
        projected_total_annual_miles=proj_tot,
        department=department,
        cost_center=cost_center,
        program_id=program_id,
    )
    # Note: active termination / rehire intervals are evaluated chronologically by employee_events;
    # keep Employee.termination_date synced only when the latest lifecycle event was termination.
    latest_lifecycle = [
        ev for ev in ordered_events if ev["event_type"] in {"hire", "rehire", "termination"}
    ]
    if latest_lifecycle and latest_lifecycle[-1]["event_type"] == "termination":
        emp.termination_date = termination_date
    return emp, ledger_events


def ingest_hris_webhook(
    ledger: FavrLedger,
    auth: AuthStore | None,
    event: HrisWebhookEvent,
    *,
    default_program_id: str = "MAIN",
) -> dict[str, Any]:
    """Ingest an HRIS lifecycle webhook idempotently and converge out-of-order deliveries."""
    payload_sha = canonical_webhook_payload_sha256(event)
    payload_json = json.dumps(event.payload, sort_keys=True)
    now_utc = datetime.now(timezone.utc).isoformat()

    with ledger._connect(immediate=True) as conn:
        existing_deliv = conn.execute(
            "SELECT payload_sha256, status FROM hris_webhook_deliveries WHERE delivery_id = ?",
            (event.delivery_id,),
        ).fetchone()
        if existing_deliv is not None:
            if str(existing_deliv["payload_sha256"]) != payload_sha:
                raise ValueError(
                    f"Webhook delivery_id collision for '{event.delivery_id}' with mismatched payload digest."
                )
            return {
                "status": "duplicate_ignored",
                "idempotent": True,
                "delivery_id": event.delivery_id,
                "employee_id": event.employee_id,
                "event_type": event.event_type,
                "payload_sha256": payload_sha,
            }

        conn.execute(
            """
            INSERT INTO hris_webhook_deliveries (
                delivery_id, provider, event_type, employee_id, effective_date,
                payload_sha256, payload_json, status, received_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.delivery_id,
                event.provider,
                event.event_type,
                event.employee_id,
                event.effective_date.isoformat(),
                payload_sha,
                payload_json,
                "processed",
                now_utc,
            ),
        )

        # Fetch all stored webhook deliveries for this employee and replay in canonical chronological order
        rows = conn.execute(
            """
            SELECT delivery_id, provider, event_type, employee_id, effective_date, payload_json
            FROM hris_webhook_deliveries
            WHERE employee_id = ?
            """,
            (event.employee_id,),
        ).fetchall()

        all_events = [
            {
                "delivery_id": str(r["delivery_id"]),
                "provider": str(r["provider"]),
                "event_type": str(r["event_type"]),
                "employee_id": str(r["employee_id"]),
                "effective_date": str(r["effective_date"]),
                "payload": json.loads(r["payload_json"]),
            }
            for r in rows
        ]
        all_events.sort(
            key=lambda item: (
                item["effective_date"],
                _EVENT_ORDER.get(item["event_type"], 99),
                item["delivery_id"],
            )
        )

        emp_row = conn.execute(
            "SELECT employee_json FROM employees WHERE employee_id = ?",
            (event.employee_id,),
        ).fetchone()
        existing_emp = (
            Employee.model_validate_json(
                ledger._unseal_text(emp_row["employee_json"], aad=f"employee:{event.employee_id}")
            )
            if emp_row is not None
            else None
        )

        # When any HRIS hire event exists for this employee, reconstruct cleanly from events
        # (prevents earlier address_changed or out-of-order updates from being lost or corrupted).
        has_hire_delivery = any(ev["event_type"] == "hire" for ev in all_events)
        materialized_emp, ledger_events = _materialize_employee_from_events(
            event.employee_id,
            all_events,
            existing_emp=None if has_hire_delivery else existing_emp,
            default_program_id=default_program_id,
        )

        if materialized_emp is not None:
            sealed = ledger._seal_text(
                materialized_emp.model_dump_json(),
                aad=f"employee:{event.employee_id}",
            )
            conn.execute(
                """
                INSERT INTO employees (employee_id, employee_json) VALUES (?, ?)
                ON CONFLICT (employee_id) DO UPDATE SET employee_json = EXCLUDED.employee_json
                """,
                (event.employee_id, sealed),
            )

        for eid, emp_id, eff_dt, ev_type, ev_payload in ledger_events:
            conn.execute(
                """
                INSERT INTO employee_events
                (event_id, employee_id, effective_date, event_type, payload_json)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (event_id) DO UPDATE SET
                    employee_id = EXCLUDED.employee_id,
                    effective_date = EXCLUDED.effective_date,
                    event_type = EXCLUDED.event_type,
                    payload_json = EXCLUDED.payload_json
                """,
                (eid, emp_id, eff_dt.isoformat(), ev_type, json.dumps(ev_payload, sort_keys=True)),
            )

    if auth is not None:
        auth.append_audit_event(
            actor_user_id=f"hris:{event.provider}",
            actor_role="system",
            action=f"hris_webhook_{event.event_type}",
            target_id=event.employee_id,
            payload={
                "delivery_id": event.delivery_id,
                "effective_date": event.effective_date.isoformat(),
                "payload_sha256": payload_sha,
            },
        )

    return {
        "status": "processed",
        "idempotent": False,
        "delivery_id": event.delivery_id,
        "employee_id": event.employee_id,
        "event_type": event.event_type,
        "payload_sha256": payload_sha,
        "employee_materialized": materialized_emp is not None,
    }

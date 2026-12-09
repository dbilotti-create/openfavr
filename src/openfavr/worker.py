"""Background worker for scheduled 30/60-day compliance clocks, snapshot checks, and IMAP ingestion."""

from __future__ import annotations

import calendar
import imaplib
import json
import os
import time
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

from .autonomous_close import run_preclose_t5_dry_run
from .clocks import dispatch_alerts, evaluate_compliance_clocks
from .crypto import PiiVault
from .data_loader import SnapshotStore
from .db import is_postgres_dsn
from .notify import SlackWebhookSender, SmtpEmailSender
from .offline_verifier import export_self_proving_bundle
from .paths import resolve_snapshot_dir
from .portal import FavrPortalService


ImapFetcher = Callable[[], list[bytes]]
ImapClientFactory = Callable[[str, int], Any]


def fetch_unseen_imap_emails(imap_client_factory: ImapClientFactory | None = None) -> list[bytes]:
    """Peek unseen IMAP driver .eml messages without marking Seen prematurely."""
    host = os.environ.get("OPENFAVR_IMAP_HOST", "").strip()
    user = os.environ.get("OPENFAVR_IMAP_USER", "").strip()
    password = os.environ.get("OPENFAVR_IMAP_PASSWORD", "")
    if not (host and user and password):
        return []
    port = int(os.environ.get("OPENFAVR_IMAP_PORT", "993").strip() or "993")
    folder = os.environ.get("OPENFAVR_IMAP_FOLDER", "INBOX").strip() or "INBOX"

    raw_messages: list[bytes] = []
    client = (imap_client_factory or imaplib.IMAP4_SSL)(host, port)
    try:
        client.login(user, password)
        client.select(folder)
        status, data = client.uid("search", None, "UNSEEN")
        if status != "OK" or not data or not data[0]:
            return []
        for uid_b in data[0].split():
            st_f, msg_data = client.uid("fetch", uid_b, "(BODY.PEEK[])")
            if st_f == "OK" and msg_data and isinstance(msg_data[0], tuple):
                raw_messages.append(msg_data[0][1])
    finally:
        try:
            client.logout()
        except Exception:
            pass
    return raw_messages


def process_imap_mailbox(
    svc: FavrPortalService,
    ref_date: date,
    *,
    imap_client_factory: ImapClientFactory | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Poll IMAP via UID + BODY.PEEK[], commit each message independently, and mark Seen only on success."""
    host = os.environ.get("OPENFAVR_IMAP_HOST", "").strip()
    user = os.environ.get("OPENFAVR_IMAP_USER", "").strip()
    password = os.environ.get("OPENFAVR_IMAP_PASSWORD", "")
    if not (host and user and password):
        return [], []
    port = int(os.environ.get("OPENFAVR_IMAP_PORT", "993").strip() or "993")
    folder = os.environ.get("OPENFAVR_IMAP_FOLDER", "INBOX").strip() or "INBOX"
    mailbox_key = f"{host}:{port}/{folder}/{user}"

    ingested: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    client = (imap_client_factory or imaplib.IMAP4_SSL)(host, port)
    try:
        client.login(user, password)
        client.select(folder)
        status, data = client.uid("search", None, "UNSEEN")
        if status != "OK" or not data or not data[0]:
            return [], []
        for uid_b in data[0].split():
            uid = uid_b.decode("ascii", errors="ignore") if isinstance(uid_b, bytes) else str(uid_b)
            if svc.auth.is_imap_uid_processed(mailbox_key, uid):
                client.uid("store", uid_b, "+FLAGS", "(\\Seen)")
                continue
            st_f, msg_data = client.uid("fetch", uid_b, "(BODY.PEEK[])")
            if st_f != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                failed.append({"uid": uid, "error": "Failed to fetch BODY.PEEK[] payload"})
                continue
            raw_eml = msg_data[0][1]
            try:
                res = svc.ingest_inbound_email(raw_eml, as_of_date=ref_date)
                svc.auth.record_imap_uid(mailbox_key, uid, "ingested", res.get("employee_id", ""))
                client.uid("store", uid_b, "+FLAGS", "(\\Seen)")
                ingested.append({"uid": uid, **res})
            except Exception as exc:
                svc.auth.record_imap_uid(mailbox_key, uid, "failed", str(exc))
                failed.append({"uid": uid, "error": str(exc)})
    finally:
        try:
            client.logout()
        except Exception:
            pass
    return ingested, failed


def _resolve_worker_db_target(db_path: Path | str | None = None) -> Path | str:
    """Resolve worker storage target matching web app priority: explicit -> DATABASE_URL -> OPENFAVR_PORTAL_DB -> default SQLite."""
    if db_path is not None and str(db_path).strip():
        return db_path if isinstance(db_path, Path) else str(db_path).strip()
    env_pg = os.environ.get("DATABASE_URL", "").strip()
    if env_pg:
        return env_pg
    env_db = os.environ.get("OPENFAVR_PORTAL_DB", "").strip()
    if env_db:
        return env_db
    return "build/openfavr_portal.sqlite"


def _write_worker_heartbeat(db_target: Path | str, *, status: str, ref_date: date) -> Path:
    """Persist an atomic JSON heartbeat for Docker / Compose health probes in all worker states."""
    hb_target = os.environ.get("OPENFAVR_WORKER_HEARTBEAT", "").strip()
    if hb_target:
        hb_path = Path(hb_target)
    elif not is_postgres_dsn(db_target):
        raw_s = str(db_target).strip()
        if raw_s.startswith("sqlite:///"):
            raw_s = raw_s[len("sqlite:///") :]
        hb_path = Path(raw_s).parent / ".worker_heartbeat.json"
    elif Path("/data/state").exists():
        hb_path = Path("/data/state/.worker_heartbeat.json")
    else:
        hb_path = Path("build/.worker_heartbeat.json")
    hb_path.parent.mkdir(parents=True, exist_ok=True)
    hb_tmp = hb_path.with_suffix(".tmp")
    hb_tmp.write_text(
        json.dumps(
            {
                "status": status,
                "epoch": time.time(),
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                "as_of_date": ref_date.isoformat(),
                "pid": os.getpid(),
            }
        ),
        encoding="utf-8",
    )
    os.replace(hb_tmp, hb_path)
    return hb_path


def run_worker_cycle(
    db_path: Path | str | None = None,
    program_id: str = "MAIN",
    as_of_date: date | None = None,
    snapshot_dir: Path | str | None = None,
    ratebook_db: Path | str | None = None,
    pii_vault: PiiVault | None = None,
    email_sender: Any | None = None,
    admin_emails: list[str] | None = None,
    slack_sender: Any | None = None,
    imap_fetcher: ImapFetcher | None = None,
    imap_client_factory: ImapClientFactory | None = None,
    enable_autonomous_preclose: bool = False,
    reserve_budget_usd: Decimal = Decimal("500.00"),
    base_url: str = "http://localhost:8000",
    enable_tsa_anchoring: bool = False,
    tsa_url: str | None = None,
    bundle_out_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Execute one deterministic background worker cycle (clocks, snapshot age, IMAP email-in)."""
    ref_date = as_of_date or date.today()
    resolved_db = _resolve_worker_db_target(db_path)
    snap_dir = resolve_snapshot_dir(snapshot_dir)
    vault = pii_vault if pii_vault is not None else PiiVault.from_env()
    svc = FavrPortalService(
        resolved_db,
        ratebook_db=ratebook_db,
        snapshot_dir=snap_dir,
        pii_vault=vault,
    )
    if svc.auth.needs_setup():
        _write_worker_heartbeat(resolved_db, status="waiting_for_setup", ref_date=ref_date)
        return {"status": "waiting_for_setup", "as_of_date": ref_date.isoformat()}

    try:
        svc.ledger.get_program(program_id)
    except KeyError:
        _write_worker_heartbeat(resolved_db, status="waiting_for_program", ref_date=ref_date)
        return {"status": "waiting_for_program", "as_of_date": ref_date.isoformat(), "program_id": program_id}

    store = SnapshotStore(snap_dir, ratebook_db=ratebook_db, verify=True)
    fuel_week = date.fromisoformat(str(store.eia_fuel["week_ending"]))
    fuel_age_days = (ref_date - fuel_week).days

    clocks = evaluate_compliance_clocks(svc.ledger, program_id, ref_date, store)
    em_sender = email_sender if email_sender is not None else SmtpEmailSender.from_env()
    sl_sender = slack_sender if slack_sender is not None else SlackWebhookSender.from_env()
    resolved_admins = admin_emails or [
        u["email"] for u in svc.auth.list_users() if u["role"] == "admin" and u["active"]
    ]

    dispatched: dict[str, Any] = {"deliveries": []}
    if clocks.alerts:
        dispatched = dispatch_alerts(
            clocks,
            auth_store=svc.auth,
            actor_user_id="openfavr_worker",
            email_sender=em_sender,
            admin_emails=resolved_admins,
            slack_sender=sl_sender,
        )

    ingested_emails: list[dict[str, Any]] = []
    failed_emails: list[dict[str, Any]] = []
    if imap_fetcher is not None:
        for idx, raw_eml in enumerate(imap_fetcher(), start=1):
            try:
                ingested_emails.append(svc.ingest_inbound_email(raw_eml, as_of_date=ref_date))
            except Exception as exc:
                failed_emails.append({"index": idx, "error": str(exc)})
    else:
        ingested_emails, failed_emails = process_imap_mailbox(
            svc, ref_date, imap_client_factory=imap_client_factory
        )

    autonomous_preclose: dict[str, Any] | None = None
    if enable_autonomous_preclose:
        month_end = date(ref_date.year, ref_date.month, calendar.monthrange(ref_date.year, ref_date.month)[1])
        cym = ref_date.strftime("%Y-%m")
        already_closed = any(c["period_ym"] == cym for c in svc.ledger.list_period_closes())
        if (month_end - ref_date).days <= 5 and not already_closed:
            autonomous_preclose = run_preclose_t5_dry_run(
                svc,
                None,
                cym,
                as_of_date=ref_date,
                program_id=program_id,
                reserve_budget_usd=reserve_budget_usd,
                base_url=base_url,
                email_sender=em_sender,
                slack_sender=sl_sender,
                controller_emails=resolved_admins,
                actor_user_id="openfavr_worker",
                actor_role="payroll",
            )

    tsa_anchor: dict[str, Any] | None = None
    if enable_tsa_anchoring:
        has_scoped_closes = any(
            int(c["tax_year"]) == ref_date.year and str(c.get("program_id", "MAIN")) in {program_id, "ALL"}
            for c in svc.ledger.list_period_closes()
        )
        if not has_scoped_closes:
            tsa_anchor = {"status": "skipped_no_sealed_closes", "tax_year": ref_date.year}
        else:
            b_dir = (
                Path(bundle_out_dir)
                if bundle_out_dir is not None
                else (
                    (Path(str(resolved_db)).parent / f"bundle_{ref_date.isoformat()}")
                    if not is_postgres_dsn(resolved_db)
                    else Path(f"build/bundle_{ref_date.isoformat()}")
                )
            )
            tsa_anchor = export_self_proving_bundle(
                svc,
                None,
                program_id=program_id,
                tax_year=ref_date.year,
                output_dir=b_dir,
                tsa_url=tsa_url,
                actor_user_id="openfavr_worker",
                actor_role="auditor",
            )

    result = {
        "status": "ok",
        "as_of_date": ref_date.isoformat(),
        "program_id": program_id,
        "snapshot_id": store.snapshot_id,
        "fuel_age_days": fuel_age_days,
        "snapshot_stale": fuel_age_days > 45,
        "alerts_critical": clocks.critical_count,
        "alerts_warning": clocks.warning_count,
        "deliveries_count": len(dispatched.get("deliveries", [])),
        "emails_ingested": len(ingested_emails),
        "emails_failed": len(failed_emails),
        "ingested_details": ingested_emails,
        "failed_details": failed_emails,
        "autonomous_preclose": autonomous_preclose,
        "tsa_anchor": tsa_anchor,
    }
    _write_worker_heartbeat(resolved_db, status="ok", ref_date=ref_date)
    return result


def run_worker_loop(
    interval_seconds: int = 3600,
    max_cycles: int | None = None,
    setup_retry_seconds: int = 5,
    **kwargs: Any,
) -> list[dict[str, Any]]:
    """Run scheduled worker ticks in a loop with bounded fast retries while waiting for setup."""
    reports: list[dict[str, Any]] = []
    count = 0
    while max_cycles is None or count < max_cycles:
        res = run_worker_cycle(**kwargs)
        reports.append(res)
        count += 1
        if max_cycles is not None and count >= max_cycles:
            break
        if res.get("status") in {"waiting_for_setup", "waiting_for_program"}:
            time.sleep(max(1, min(interval_seconds, setup_retry_seconds)))
        else:
            time.sleep(max(1, interval_seconds))
    return reports

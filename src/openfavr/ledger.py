"""Append-only SQLite monthly/quarterly FAVR payroll close ledger."""

from __future__ import annotations

import calendar
import hashlib
import json
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator

from .calculator import (
    calculate_driver_rate,
    compute_coverage_proration,
    evaluate_standard_auto_ceiling,
    resolve_standard_auto,
)
from .compliance import EMPLOYER_FICA_RATE
from .crypto import PiiDecryptionError, PiiVault
from .data_loader import SnapshotStore
from .db import DatabaseIntegrityError, UnifiedConnection, is_postgres_dsn, open_db_connection
from .mileage_validator import audit_mileage_logs
from .models import (
    Employee,
    FavrProgramConfig,
    Locality,
    MileageTrip,
    VehicleDeclaration,
    q_cent,
)


class PeriodAlreadyClosedError(RuntimeError):
    """Raised when attempting to re-close an already sealed accounting period."""


def canonical_period_ym(period_ym: str) -> str:
    """Validate and normalize YYYY-M / YYYY-MM into strict canonical YYYY-MM form."""
    txt = (period_ym or "").strip()
    parts = txt.split("-")
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        raise ValueError(f"Invalid period_ym {period_ym!r}: expected YYYY-MM")
    year, month = int(parts[0]), int(parts[1])
    if year < 1900 or year > 2999 or month < 1 or month > 12:
        raise ValueError(f"Invalid period_ym {period_ym!r}: month must be 1..12")
    return f"{year:04d}-{month:02d}"


class FavrLedger:
    """Append-only dual-engine ledger for monthly FAVR payroll closes, Form 941, and W-2 Box 12L."""

    def __init__(self, db_path: Path | str, pii_vault: PiiVault | None = None) -> None:
        self._is_postgres = is_postgres_dsn(db_path)
        self.db_path: Path | str = str(db_path) if self._is_postgres else Path(db_path)
        if not self._is_postgres:
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.pii_vault = pii_vault
        self._init_schema()

    def _seal_text(self, plaintext: str, aad: str) -> str:
        if self.pii_vault is not None:
            return self.pii_vault.encrypt_text(plaintext, aad=aad)
        return plaintext

    def _unseal_text(self, stored: str, aad: str) -> str:
        if PiiVault.is_encrypted(stored):
            if self.pii_vault is None:
                raise PiiDecryptionError("Encrypted PII encountered but no PiiVault key is configured")
            return self.pii_vault.decrypt_text(stored, aad=aad)
        return stored

    @contextmanager
    def _connect(self, immediate: bool = False) -> Iterator[UnifiedConnection]:
        with open_db_connection(self.db_path, immediate=immediate) as conn:
            yield conn

    def _init_schema(self) -> None:
        with self._connect(immediate=self._is_postgres) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS programs (
                    program_id TEXT PRIMARY KEY,
                    config_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS employees (
                    employee_id TEXT PRIMARY KEY,
                    employee_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS employee_events (
                    event_id TEXT PRIMARY KEY,
                    employee_id TEXT NOT NULL,
                    effective_date TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS declarations (
                    decl_id TEXT PRIMARY KEY,
                    employee_id TEXT NOT NULL,
                    declaration_type TEXT NOT NULL,
                    submitted_date TEXT NOT NULL,
                    coverage_start_date TEXT NOT NULL,
                    policy_expiration_date TEXT,
                    declaration_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mileage_trips (
                    trip_id TEXT PRIMARY KEY,
                    employee_id TEXT NOT NULL,
                    trip_date TEXT NOT NULL,
                    period_ym TEXT NOT NULL,
                    trip_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS shortfall_claims (
                    claim_id TEXT PRIMARY KEY,
                    employee_id TEXT NOT NULL,
                    period_ym TEXT NOT NULL,
                    state TEXT NOT NULL,
                    documented_actual_cost TEXT NOT NULL,
                    approved_true_up TEXT NOT NULL,
                    receipt_ref TEXT NOT NULL,
                    status TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS period_closes (
                    period_ym TEXT PRIMARY KEY,
                    tax_year INTEGER NOT NULL,
                    quarter INTEGER NOT NULL,
                    snapshot_id TEXT NOT NULL,
                    snapshot_sha256 TEXT NOT NULL,
                    plan_compliant INTEGER NOT NULL,
                    qualifying_count INTEGER NOT NULL,
                    total_tax_free TEXT NOT NULL,
                    total_taxable_wages TEXT NOT NULL,
                    total_true_up TEXT NOT NULL,
                    total_employer_fica TEXT NOT NULL,
                    seal_sha256 TEXT NOT NULL,
                    policy_snapshot_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS encrypted_documents (
                    doc_id TEXT PRIMARY KEY,
                    employee_id TEXT NOT NULL,
                    doc_type TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    content_blob BLOB NOT NULL,
                    encrypted INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS declaration_reviews (
                    decl_id TEXT PRIMARY KEY,
                    employee_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    issues_json TEXT NOT NULL,
                    reviewer_note TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS export_artifacts (
                    artifact_id TEXT PRIMARY KEY,
                    period_ym TEXT NOT NULL,
                    artifact_type TEXT NOT NULL,
                    employee_id TEXT,
                    filename TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS period_adjustments (
                    adj_id TEXT PRIMARY KEY,
                    target_open_period_ym TEXT NOT NULL,
                    original_closed_period_ym TEXT NOT NULL,
                    employee_id TEXT NOT NULL,
                    adjustment_type TEXT NOT NULL,
                    tax_free_delta TEXT NOT NULL,
                    taxable_delta TEXT NOT NULL,
                    true_up_delta TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS period_line_items (
                    period_ym TEXT NOT NULL,
                    employee_id TEXT NOT NULL,
                    employee_name TEXT NOT NULL,
                    state TEXT NOT NULL,
                    active_days INTEGER NOT NULL,
                    days_in_month INTEGER NOT NULL,
                    substantiated_miles TEXT NOT NULL,
                    fixed_paid TEXT NOT NULL,
                    variable_paid TEXT NOT NULL,
                    high_mileage_paid TEXT NOT NULL,
                    ca_2802_true_up TEXT NOT NULL,
                    irs_standard_cap TEXT NOT NULL,
                    tax_free_reimbursement TEXT NOT NULL,
                    taxable_high_mileage_wages TEXT NOT NULL,
                    taxable_noncompliant_excess TEXT NOT NULL,
                    employer_fica_tax TEXT NOT NULL,
                    depreciation_in_fixed TEXT NOT NULL,
                    compliant INTEGER NOT NULL,
                    reasons_json TEXT NOT NULL,
                    PRIMARY KEY (period_ym, employee_id)
                );
                CREATE TABLE IF NOT EXISTS close_policies (
                    program_id TEXT PRIMARY KEY,
                    auto_heal_strict_state_floor INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    hold_payment_on_pending_review INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS vin_decode_cache (
                    vin TEXT PRIMARY KEY,
                    model_year INTEGER,
                    make TEXT NOT NULL,
                    model TEXT NOT NULL,
                    trim TEXT NOT NULL DEFAULT '',
                    body_class TEXT NOT NULL DEFAULT '',
                    fuel_type TEXT NOT NULL DEFAULT '',
                    drive_type TEXT NOT NULL DEFAULT '',
                    error_code TEXT NOT NULL DEFAULT '',
                    raw_json TEXT NOT NULL,
                    fetched_at_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS hris_webhook_deliveries (
                    delivery_id TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    employee_id TEXT NOT NULL,
                    effective_date TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    received_at_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS autonomous_close_runs (
                    run_id TEXT PRIMARY KEY,
                    period_ym TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    as_of_date TEXT NOT NULL,
                    status TEXT NOT NULL,
                    auto_approved INTEGER NOT NULL,
                    exceptions_json TEXT NOT NULL,
                    nudges_json TEXT NOT NULL,
                    drift_json TEXT NOT NULL,
                    true_up_total TEXT NOT NULL,
                    reserve_cap TEXT NOT NULL,
                    seal_sha256 TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS paycheck_reconciliations (
                    recon_id TEXT PRIMARY KEY,
                    period_ym TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    batch_ref TEXT NOT NULL,
                    status TEXT NOT NULL,
                    expected_total TEXT NOT NULL,
                    actual_total TEXT NOT NULL,
                    net_delta TEXT NOT NULL,
                    employee_deltas_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS merkle_anchors (
                    anchor_id TEXT PRIMARY KEY,
                    tax_year INTEGER NOT NULL,
                    merkle_root_sha256 TEXT NOT NULL,
                    leaf_count INTEGER NOT NULL,
                    tsa_provider TEXT NOT NULL,
                    serial_number TEXT NOT NULL,
                    gen_time_utc TEXT NOT NULL,
                    bundle_dir TEXT NOT NULL,
                    anchor_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            self._migrate_canonical_periods(conn)
            self._ensure_v031_columns(conn)
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_period_closes_canon_ym ON period_closes(tax_year, period_ym)"
            )

    def _ensure_v031_columns(self, conn: UnifiedConnection) -> None:
        """Add v0.3.1 schema columns idempotently on existing SQLite or PostgreSQL databases."""
        targets = (
            ("period_closes", "policy_snapshot_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("close_policies", "hold_payment_on_pending_review", "INTEGER NOT NULL DEFAULT 0"),
        )
        for table, col, col_def in targets:
            if conn.is_postgres:
                rows = conn.execute(
                    "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = ?",
                    (table,),
                ).fetchall()
                existing_cols = {str(r["column_name"]) for r in rows}
            else:
                rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
                existing_cols = {str(r["name"]) for r in rows}
            if col not in existing_cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_def}")

    def _migrate_canonical_periods(self, conn: UnifiedConnection) -> None:
        """Detect canonical period_ym collisions and normalize existing YYYY-M keys safely."""
        closes = conn.execute("SELECT period_ym, tax_year FROM period_closes").fetchall()
        seen_canon: dict[str, str] = {}
        renames: list[tuple[str, str]] = []
        for row in closes:
            raw = str(row["period_ym"])
            canon = canonical_period_ym(raw)
            if canon in seen_canon:
                raise RuntimeError(
                    f"Existing database contains duplicate period closes for {canon}: {seen_canon[canon]!r} and {raw!r}"
                )
            seen_canon[canon] = raw
            if raw != canon:
                renames.append((raw, canon))
        for raw, canon in renames:
            conn.execute("UPDATE period_closes SET period_ym = ? WHERE period_ym = ?", (canon, raw))
        for table in ("period_line_items", "mileage_trips", "shortfall_claims", "export_artifacts"):
            distinct_p = conn.execute(f"SELECT DISTINCT period_ym FROM {table}").fetchall()
            for r in distinct_p:
                raw = str(r["period_ym"])
                canon = canonical_period_ym(raw)
                if raw != canon:
                    if table == "period_line_items":
                        collision = conn.execute(
                            "SELECT employee_id FROM period_line_items WHERE period_ym = ? INTERSECT SELECT employee_id FROM period_line_items WHERE period_ym = ?",
                            (canon, raw),
                        ).fetchall()
                        if collision:
                            raise RuntimeError(f"Duplicate period_line_items collision for {canon} and {raw}")
                    conn.execute(f"UPDATE {table} SET period_ym = ? WHERE period_ym = ?", (canon, raw))
        adj_rows = conn.execute(
            "SELECT adj_id, target_open_period_ym, original_closed_period_ym FROM period_adjustments"
        ).fetchall()
        for r in adj_rows:
            t_canon = canonical_period_ym(str(r["target_open_period_ym"]))
            o_canon = canonical_period_ym(str(r["original_closed_period_ym"]))
            if t_canon != r["target_open_period_ym"] or o_canon != r["original_closed_period_ym"]:
                conn.execute(
                    "UPDATE period_adjustments SET target_open_period_ym = ?, original_closed_period_ym = ? WHERE adj_id = ?",
                    (t_canon, o_canon, r["adj_id"]),
                )

    def set_close_policy(
        self,
        program_id: str,
        auto_heal_strict_state_floor: bool,
        hold_payment_on_pending_review: bool | None = None,
    ) -> None:
        now_iso = date.today().isoformat()
        with self._connect(immediate=True) as conn:
            if hold_payment_on_pending_review is None:
                existing = conn.execute(
                    "SELECT hold_payment_on_pending_review FROM close_policies WHERE program_id = ?",
                    (program_id,),
                ).fetchone()
                hold_flag = int(existing["hold_payment_on_pending_review"]) if existing is not None else 0
            else:
                hold_flag = 1 if hold_payment_on_pending_review else 0
            conn.execute(
                """
                INSERT INTO close_policies (
                    program_id, auto_heal_strict_state_floor, updated_at, hold_payment_on_pending_review
                )
                VALUES (?, ?, ?, ?)
                ON CONFLICT (program_id) DO UPDATE SET
                    auto_heal_strict_state_floor = EXCLUDED.auto_heal_strict_state_floor,
                    updated_at = EXCLUDED.updated_at,
                    hold_payment_on_pending_review = EXCLUDED.hold_payment_on_pending_review
                """,
                (program_id, 1 if auto_heal_strict_state_floor else 0, now_iso, hold_flag),
            )

    def get_close_policy(self, program_id: str, default: bool = True) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT auto_heal_strict_state_floor FROM close_policies WHERE program_id = ?",
                (program_id,),
            ).fetchone()
        if row is None:
            return default
        return bool(int(row["auto_heal_strict_state_floor"]))

    def get_close_hold_policy(self, program_id: str, default: bool = False) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT hold_payment_on_pending_review FROM close_policies WHERE program_id = ?",
                (program_id,),
            ).fetchone()
        if row is None:
            return default
        return bool(int(row["hold_payment_on_pending_review"]))

    def get_closed_period_program(self, period_ym: str, program_id: str) -> FavrProgramConfig:
        """Return the frozen close-time FavrProgramConfig when stored, else current program config."""
        period_ym = canonical_period_ym(period_ym)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT policy_snapshot_json FROM period_closes WHERE period_ym = ?",
                (period_ym,),
            ).fetchone()
        if row is not None and row["policy_snapshot_json"]:
            try:
                snap = json.loads(row["policy_snapshot_json"])
                progs = snap.get("programs") if isinstance(snap, dict) else None
                if isinstance(progs, dict) and program_id in progs:
                    return FavrProgramConfig.model_validate(progs[program_id])
            except Exception:
                pass
        return self.get_program(program_id)

    def list_program_ids(self) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT program_id FROM programs ORDER BY program_id ASC").fetchall()
        return [str(r["program_id"]) for r in rows]

    def upsert_program(self, program_id: str, program: FavrProgramConfig) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO programs (program_id, config_json) VALUES (?, ?)
                ON CONFLICT (program_id) DO UPDATE SET config_json = EXCLUDED.config_json
                """,
                (program_id, program.model_dump_json()),
            )

    def get_program(self, program_id: str) -> FavrProgramConfig:
        with self._connect() as conn:
            row = conn.execute("SELECT config_json FROM programs WHERE program_id = ?", (program_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown program_id: {program_id}")
        return FavrProgramConfig.model_validate_json(row["config_json"])

    def upsert_employee(self, employee: Employee) -> None:
        sealed = self._seal_text(employee.model_dump_json(), aad=f"employee:{employee.employee_id}")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO employees (employee_id, employee_json) VALUES (?, ?)
                ON CONFLICT (employee_id) DO UPDATE SET employee_json = EXCLUDED.employee_json
                """,
                (employee.employee_id, sealed),
            )

    def _upsert_program_and_employees_in_conn(
        self,
        conn: UnifiedConnection,
        program_id: str,
        program: FavrProgramConfig,
        employees: list[Employee],
    ) -> None:
        """Persist program config and encrypted employee roster inside a caller-managed tx."""
        conn.execute(
            """
            INSERT INTO programs (program_id, config_json) VALUES (?, ?)
            ON CONFLICT (program_id) DO UPDATE SET config_json = EXCLUDED.config_json
            """,
            (program_id, program.model_dump_json()),
        )
        for emp in employees:
            sealed = self._seal_text(emp.model_dump_json(), aad=f"employee:{emp.employee_id}")
            conn.execute(
                """
                INSERT INTO employees (employee_id, employee_json) VALUES (?, ?)
                ON CONFLICT (employee_id) DO UPDATE SET employee_json = EXCLUDED.employee_json
                """,
                (emp.employee_id, sealed),
            )

    def record_event(
        self,
        event_id: str,
        employee_id: str,
        effective_date: date,
        event_type: str,
        payload: dict[str, Any],
    ) -> None:
        with self._connect() as conn:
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
                (event_id, employee_id, effective_date.isoformat(), event_type, json.dumps(payload)),
            )

    def record_declaration(self, decl_id: str, decl: VehicleDeclaration) -> None:
        sealed = self._seal_text(decl.model_dump_json(), aad=f"decl:{decl_id}")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO declarations
                (decl_id, employee_id, declaration_type, submitted_date, coverage_start_date, policy_expiration_date, declaration_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (decl_id) DO UPDATE SET
                    employee_id = EXCLUDED.employee_id,
                    declaration_type = EXCLUDED.declaration_type,
                    submitted_date = EXCLUDED.submitted_date,
                    coverage_start_date = EXCLUDED.coverage_start_date,
                    policy_expiration_date = EXCLUDED.policy_expiration_date,
                    declaration_json = EXCLUDED.declaration_json
                """,
                (
                    decl_id,
                    decl.employee_id,
                    decl.declaration_type,
                    decl.submitted_date.isoformat(),
                    decl.coverage_start_date.isoformat(),
                    decl.policy_expiration_date.isoformat() if decl.policy_expiration_date else None,
                    sealed,
                ),
            )

    def record_trips(self, trips: list[MileageTrip]) -> None:
        if not trips:
            return
        with self._connect(immediate=True) as conn:
            seen_batch: dict[str, str] = {}
            for t in trips:
                prev_emp = seen_batch.get(t.trip_id)
                if prev_emp is not None and prev_emp != t.employee_id:
                    raise ValueError(
                        f"Trip ID collision for '{t.trip_id}': owned by '{prev_emp}', cannot overwrite with '{t.employee_id}'."
                    )
                row = conn.execute(
                    "SELECT employee_id FROM mileage_trips WHERE trip_id = ?",
                    (t.trip_id,),
                ).fetchone()
                if row is not None and str(row["employee_id"]) != t.employee_id:
                    raise ValueError(
                        f"Trip ID collision for '{t.trip_id}': existing owner '{row['employee_id']}' preserved."
                    )
                seen_batch[t.trip_id] = t.employee_id
            conn.executemany(
                """
                INSERT INTO mileage_trips (trip_id, employee_id, trip_date, period_ym, trip_json)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (trip_id) DO UPDATE SET
                    employee_id = EXCLUDED.employee_id,
                    trip_date = EXCLUDED.trip_date,
                    period_ym = EXCLUDED.period_ym,
                    trip_json = EXCLUDED.trip_json
                """,
                [
                    (
                        t.trip_id,
                        t.employee_id,
                        t.trip_date.isoformat(),
                        f"{t.trip_date.year:04d}-{t.trip_date.month:02d}",
                        self._seal_text(t.model_dump_json(), aad=f"trip:{t.trip_id}"),
                    )
                    for t in trips
                ],
            )

    def record_shortfall_claim(
        self,
        claim_id: str,
        employee_id: str,
        period_ym: str,
        state: str,
        documented_actual_cost: Decimal,
        approved_true_up: Decimal,
        receipt_ref: str = "",
        status: str = "approved",
    ) -> None:
        period_ym = canonical_period_ym(period_ym)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO shortfall_claims
                (claim_id, employee_id, period_ym, state, documented_actual_cost, approved_true_up, receipt_ref, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (claim_id) DO UPDATE SET
                    employee_id = EXCLUDED.employee_id,
                    period_ym = EXCLUDED.period_ym,
                    state = EXCLUDED.state,
                    documented_actual_cost = EXCLUDED.documented_actual_cost,
                    approved_true_up = EXCLUDED.approved_true_up,
                    receipt_ref = EXCLUDED.receipt_ref,
                    status = EXCLUDED.status
                """,
                (
                    claim_id,
                    employee_id,
                    period_ym,
                    state.strip().upper(),
                    str(q_cent(documented_actual_cost)),
                    str(q_cent(approved_true_up)),
                    receipt_ref,
                    status,
                ),
            )

    def close_month(
        self,
        program_id: str,
        period_ym: str,
        store: SnapshotStore,
        auto_heal_strict_state_floor: bool = False,
        enforce_sequential: bool = True,
        hold_payment_on_pending_review: bool = False,
    ) -> dict[str, Any]:
        """Close and cryptographically seal one monthly FAVR payroll period."""
        return self.close_month_multi_profile(
            [program_id],
            period_ym=period_ym,
            store=store,
            auto_heal_strict_state_floor=auto_heal_strict_state_floor,
            enforce_sequential=enforce_sequential,
            hold_payment_on_pending_review=hold_payment_on_pending_review,
        )

    def close_month_multi_profile(
        self,
        program_ids: list[str],
        period_ym: str,
        store: SnapshotStore,
        auto_heal_strict_state_floor: bool = False,
        dry_run: bool = False,
        enforce_sequential: bool = True,
        hold_payment_on_pending_review: bool = False,
    ) -> dict[str, Any]:
        """Close one or more FAVR vehicle profiles for a month, consolidating payroll/GL/941."""
        if not program_ids:
            raise ValueError("program_ids must contain at least one program_id")
        clean_pids = [p.strip() for p in program_ids if p.strip()]
        if not clean_pids or len(clean_pids) != len(program_ids):
            raise ValueError("program_ids must contain non-empty program_ids")
        if len(set(clean_pids)) != len(clean_pids):
            raise ValueError(f"Duplicate program_id supplied in program_ids={clean_pids}")
        program_ids = clean_pids

        period_ym = canonical_period_ym(period_ym)
        year_str, month_str = period_ym.split("-")
        year, month = int(year_str), int(month_str)
        days_in_month = calendar.monthrange(year, month)[1]
        month_start = date(year, month, 1)
        month_end = date(year, month, days_in_month)
        quarter = ((month - 1) // 3) + 1
        rules = store.irs_params["statutory_rules"]
        deadline_days = int(rules["declaration_deadline_days"])

        with self._connect(immediate=(not dry_run)) as conn:
            existing = conn.execute(
                "SELECT period_ym FROM period_closes WHERE period_ym = ?", (period_ym,)
            ).fetchone()
            if existing is not None:
                raise PeriodAlreadyClosedError(f"Period {period_ym} is already closed and sealed.")

            closed_year_rows = conn.execute(
                "SELECT period_ym, plan_compliant, policy_snapshot_json FROM period_closes WHERE tax_year = ? ORDER BY period_ym ASC",
                (year,),
            ).fetchall()
            closed_year_set = {canonical_period_ym(str(r["period_ym"])) for r in closed_year_rows}
            prior_year_payor_failed = False
            prior_failed_profiles: set[str] = set()
            prior_had_compliant = False
            for cr in closed_year_rows:
                pym = canonical_period_ym(str(cr["period_ym"]))
                if pym >= period_ym:
                    continue
                if int(cr["plan_compliant"]) == 1:
                    prior_had_compliant = True
                snap_raw = cr["policy_snapshot_json"] if "policy_snapshot_json" in cr.keys() else "{}"
                parsed_snap: dict[str, Any] = {}
                if snap_raw:
                    try:
                        parsed_snap = json.loads(snap_raw)
                    except Exception:
                        parsed_snap = {}
                if parsed_snap and "payor_floor_ok" in parsed_snap:
                    if not parsed_snap.get("payor_floor_ok", True):
                        prior_year_payor_failed = True
                    for pv_pid, pv_ok in (parsed_snap.get("profile_verdicts") or {}).items():
                        if not pv_ok:
                            prior_failed_profiles.add(str(pv_pid))
                elif int(cr["plan_compliant"]) == 0:
                    prior_year_payor_failed = True

            pending_review_rows = conn.execute(
                "SELECT decl_id FROM declaration_reviews WHERE status = 'pending'"
            ).fetchall()
            pending_review_decl_ids = {str(r["decl_id"]) for r in pending_review_rows}

            emp_rows = conn.execute("SELECT employee_id, employee_json FROM employees ORDER BY employee_id").fetchall()
            all_employees = [
                Employee.model_validate_json(self._unseal_text(r["employee_json"], aad=f"employee:{r['employee_id']}"))
                for r in emp_rows
            ]

            ev_rows = conn.execute(
                "SELECT employee_id, effective_date, event_type, payload_json FROM employee_events WHERE effective_date <= ? ORDER BY effective_date ASC",
                (month_end.isoformat(),),
            ).fetchall()

            decl_rows = conn.execute(
                "SELECT decl_id, declaration_json FROM declarations WHERE submitted_date <= ? ORDER BY submitted_date ASC, coverage_start_date ASC",
                (month_end.isoformat(),),
            ).fetchall()
            all_decls: list[VehicleDeclaration] = []
            decl_ids_by_emp: dict[str, list[str]] = {}
            for r in decl_rows:
                dec_obj = VehicleDeclaration.model_validate_json(
                    self._unseal_text(r["declaration_json"], aad=f"decl:{r['decl_id']}")
                )
                all_decls.append(dec_obj)
                decl_ids_by_emp.setdefault(dec_obj.employee_id, []).append(str(r["decl_id"]))

            trip_rows = conn.execute(
                "SELECT trip_id, trip_json FROM mileage_trips WHERE period_ym = ?", (period_ym,)
            ).fetchall()
            month_trips = [
                MileageTrip.model_validate_json(self._unseal_text(r["trip_json"], aad=f"trip:{r['trip_id']}"))
                for r in trip_rows
            ]

            claim_rows = conn.execute(
                "SELECT employee_id, approved_true_up FROM shortfall_claims WHERE period_ym = ? AND status = 'approved'",
                (period_ym,),
            ).fetchall()
            claims_by_emp: dict[str, Decimal] = {}
            for cr in claim_rows:
                eid = cr["employee_id"]
                claims_by_emp[eid] = q_cent(claims_by_emp.get(eid, Decimal("0.00")) + Decimal(cr["approved_true_up"]))

            adj_rows = conn.execute(
                "SELECT employee_id, tax_free_delta, taxable_delta, true_up_delta FROM period_adjustments WHERE target_open_period_ym = ?",
                (period_ym,),
            ).fetchall()
            adj_by_emp: dict[str, dict[str, Decimal]] = {}
            for ar in adj_rows:
                eid = ar["employee_id"]
                b = adj_by_emp.setdefault(
                    eid,
                    {"tax_free": Decimal("0.00"), "taxable": Decimal("0.00"), "true_up": Decimal("0.00")},
                )
                b["tax_free"] = q_cent(b["tax_free"] + Decimal(ar["tax_free_delta"]))
                b["taxable"] = q_cent(b["taxable"] + Decimal(ar["taxable_delta"]))
                b["true_up"] = q_cent(b["true_up"] + Decimal(ar["true_up_delta"]))

            prior_rows = conn.execute(
                """
                SELECT period_ym, employee_id, substantiated_miles, fixed_paid, variable_paid,
                       irs_standard_cap, tax_free_reimbursement, taxable_noncompliant_excess
                FROM period_line_items
                WHERE period_ym LIKE ? AND period_ym < ?
                """,
                (f"{year:04d}-%", period_ym),
            ).fetchall()

            events_by_emp: dict[str, list[dict[str, Any]]] = {}
            for er in ev_rows:
                events_by_emp.setdefault(er["employee_id"], []).append(
                    {
                        "effective_date": date.fromisoformat(er["effective_date"]),
                        "event_type": er["event_type"],
                        "payload": json.loads(er["payload_json"]),
                    }
                )

            configured_pids = {
                str(r["program_id"])
                for r in conn.execute("SELECT program_id FROM programs").fetchall()
            }
            active_pids_in_month: set[str] = set()
            for emp_chk in all_employees:
                if emp_chk.program_id not in configured_pids:
                    continue
                eff_hire = emp_chk.hire_date
                eff_term = emp_chk.termination_date
                for ev in events_by_emp.get(emp_chk.employee_id, []):
                    if ev["event_type"] == "termination":
                        eff_term = date.fromisoformat(ev["payload"]["termination_date"])
                    elif ev["event_type"] == "rehire":
                        eff_hire = date.fromisoformat(
                            str(ev["payload"].get("hire_date") or ev["effective_date"].isoformat())
                        )
                        eff_term = None
                if eff_hire <= month_end and (eff_term is None or eff_term >= month_start):
                    active_pids_in_month.add(emp_chk.program_id)

            missing_active_pids = sorted(active_pids_in_month - set(program_ids))
            if missing_active_pids:
                raise ValueError(
                    f"Partial close rejected for {period_ym}: active profiles {missing_active_pids} omitted; "
                    f"close all active profiles together ({sorted(active_pids_in_month)})."
                )

            use_profile_filter = len(program_ids) > 1 or any(e.program_id != "MAIN" for e in all_employees)
            scoped_emps = (
                [e for e in all_employees if e.program_id in set(program_ids)]
                if use_profile_filter
                else list(all_employees)
            )
            if enforce_sequential:
                later_closed = [ym for ym in sorted(closed_year_set) if ym > period_ym]
                if later_closed:
                    raise ValueError(
                        f"Cannot close {period_ym} out of chronological order; {later_closed[0]} is already closed."
                    )
                for prev_m in range(1, month):
                    prev_ym = f"{year:04d}-{prev_m:02d}"
                    if prev_ym in closed_year_set:
                        continue
                    prev_start = date(year, prev_m, 1)
                    prev_end = date(year, prev_m, calendar.monthrange(year, prev_m)[1])
                    any_prev_active = any(
                        e.hire_date <= prev_end and (e.termination_date is None or e.termination_date >= prev_start)
                        for e in scoped_emps
                    )
                    if any_prev_active:
                        raise ValueError(
                            f"Prior active period {prev_ym} must be closed before closing {period_ym}."
                        )

            decls_by_emp: dict[str, list[VehicleDeclaration]] = {}
            vin_first_std_cost: dict[str, Decimal] = {}
            for d in all_decls:
                decls_by_emp.setdefault(d.employee_id, []).append(d)
                vnorm = (d.vin or "").strip().upper()
                if vnorm and d.first_year_standard_auto_cost is not None and vnorm not in vin_first_std_cost:
                    vin_first_std_cost[vnorm] = q_cent(d.first_year_standard_auto_cost)

            ytd_prior: dict[str, dict[str, Decimal]] = {}
            for pr in prior_rows:
                eid = pr["employee_id"]
                bucket = ytd_prior.setdefault(
                    eid,
                    {
                        "miles": Decimal("0.00"),
                        "base_favr": Decimal("0.00"),
                        "irs_cap": Decimal("0.00"),
                        "tax_free": Decimal("0.00"),
                        "taxable_excess": Decimal("0.00"),
                    },
                )
                bucket["miles"] += Decimal(pr["substantiated_miles"])
                bucket["base_favr"] += Decimal(pr["fixed_paid"]) + Decimal(pr["variable_paid"])
                bucket["irs_cap"] += Decimal(pr["irs_standard_cap"])
                bucket["tax_free"] += Decimal(pr["tax_free_reimbursement"])
                bucket["taxable_excess"] += Decimal(pr["taxable_noncompliant_excess"])

            programs_by_pid = {
                pid: FavrProgramConfig.model_validate_json(
                    conn.execute("SELECT config_json FROM programs WHERE program_id = ?", (pid,)).fetchone()["config_json"]
                )
                if conn.execute("SELECT config_json FROM programs WHERE program_id = ?", (pid,)).fetchone() is not None
                else None
                for pid in program_ids
            }
            for pid, pcfg in programs_by_pid.items():
                if pcfg is None:
                    raise KeyError(f"Unknown program_id: {pid}")

            line_items: list[dict[str, Any]] = []
            tot_tax_free = Decimal("0.00")
            tot_taxable = Decimal("0.00")
            tot_true_up = Decimal("0.00")
            tot_auto_healed = Decimal("0.00")
            auto_healed_count = 0
            tot_fica = Decimal("0.00")
            total_qualifying = 0
            all_profiles_compliant = True
            profile_verdicts: dict[str, bool] = {}
            emp_ids_seen: set[str] = set()
            emp_program_map: dict[str, str] = {}

            per_profile_batches: list[dict[str, Any]] = []
            for pid in program_ids:
                program = programs_by_pid[pid]
                assert program is not None
                std_auto = resolve_standard_auto(program, store)
                std_cost = q_cent(std_auto.invoice_price if std_auto.invoice_price is not None else std_auto.msrp)
                employees = [e for e in all_employees if e.program_id == pid] if use_profile_filter else list(all_employees)

                chosen_basis = (
                    q_cent(program.standard_auto_cost_override)
                    if program.standard_auto_cost_override is not None
                    else std_cost
                )
                max_local_std = chosen_basis
                min_statutory_bound = store.get_max_standard_auto_cost(year)
                ret_yrs = max(1, program.retention_years)
                if std_auto.invoice_price is not None:
                    for e_chk in employees:
                        ann_tax, _, _ = store.get_dmv_and_tax(
                            e_chk.residence.state, std_cost, ret_yrs, zip_code=e_chk.residence.zip_code
                        )
                        c_basis, loc_tot, stat_bound = evaluate_standard_auto_ceiling(
                            program, std_auto, q_cent(ann_tax), store
                        )
                        chosen_basis = c_basis
                        if loc_tot > max_local_std:
                            max_local_std = loc_tot
                        if stat_bound < min_statutory_bound:
                            min_statutory_bound = stat_bound

                active_employees: list[tuple[Employee, int, list[dict[str, Any]]]] = []
                for emp in employees:
                    eff_emp = emp.model_copy(deep=True)
                    emp_events = events_by_emp.get(emp.employee_id, [])
                    for ev in emp_events:
                        if ev["event_type"] == "locality_move":
                            res_loc = ev["payload"].get("residence")
                            terr_loc = ev["payload"].get("driving_territory")
                            if res_loc:
                                eff_emp.residence = Locality(**res_loc)
                            if terr_loc:
                                eff_emp.driving_territory = Locality(**terr_loc)
                        elif ev["event_type"] == "termination":
                            eff_emp.termination_date = date.fromisoformat(ev["payload"]["termination_date"])
                        elif ev["event_type"] == "rehire":
                            eff_emp.hire_date = date.fromisoformat(
                                str(ev["payload"].get("hire_date") or ev["effective_date"].isoformat())
                            )
                            eff_emp.termination_date = None

                    if eff_emp.hire_date > month_end:
                        continue
                    if eff_emp.termination_date is not None and eff_emp.termination_date < month_start:
                        continue

                    act_start = max(month_start, eff_emp.hire_date)
                    act_end = min(month_end, eff_emp.termination_date) if eff_emp.termination_date else month_end
                    active_days = (act_end - act_start).days + 1
                    active_employees.append((eff_emp, active_days, emp_events))

                m_audit = audit_mileage_logs(
                    month_trips,
                    [e for e, _, _ in active_employees],
                    all_decls,
                    program,
                    as_of_date=month_end,
                )
                valid_by_emp: dict[str, list[MileageTrip]] = {}
                for t in m_audit.valid_trips:
                    valid_by_emp.setdefault(t.employee_id, []).append(t)

                candidate_rows: list[dict[str, Any]] = []
                for eff_emp, active_days, emp_events in active_employees:
                    eid = eff_emp.employee_id
                    emp_ids_seen.add(eid)
                    emp_program_map[eid] = pid
                    reasons: list[str] = []
                    emp_decls = decls_by_emp.get(eid, [])
                    emp_decl_ids = decl_ids_by_emp.get(eid, [])
                    latest_decl_id = emp_decl_ids[-1] if emp_decl_ids else None
                    payment_held_pending = (
                        hold_payment_on_pending_review
                        and latest_decl_id is not None
                        and latest_decl_id in pending_review_decl_ids
                    )

                    if eff_emp.is_control_employee:
                        reasons.append("IRS-6.05-CONTROL-EMPLOYEE")

                    swap_dates = [ev["effective_date"] for ev in emp_events if ev["event_type"] == "vehicle_swap"]
                    latest_swap = max(swap_dates) if swap_dates else None

                    if not emp_decls:
                        reasons.append("IRS-6.06-MISSING-DECLARATION")
                        latest_decl = None
                    else:
                        latest_decl = emp_decls[-1]
                        jan1 = date(year, 1, 1)
                        if eff_emp.hire_date < jan1:
                            yr_decls = [d for d in emp_decls if d.coverage_start_date.year == year]
                            if yr_decls:
                                first_d = yr_decls[0]
                                anchor = jan1 if first_d.declaration_type == "annual" else first_d.coverage_start_date
                                if (first_d.submitted_date - anchor).days > deadline_days:
                                    reasons.append("IRS-6.06-DECLARATION-30D")
                            elif (month_end - jan1).days >= deadline_days:
                                reasons.append("IRS-6.06-ANNUAL-RENEWAL-MISSING")
                        else:
                            init_decls = [d for d in emp_decls if d.declaration_type == "initial"]
                            if not init_decls:
                                if (month_end - eff_emp.hire_date).days >= deadline_days:
                                    reasons.append("IRS-6.06-INITIAL-DECLARATION-MISSING")
                            else:
                                if (init_decls[0].submitted_date - init_decls[0].coverage_start_date).days > deadline_days:
                                    reasons.append("IRS-6.06-DECLARATION-30D")

                        if latest_swap is not None:
                            post_swap = [
                                d for d in emp_decls
                                if d.coverage_start_date >= latest_swap or d.submitted_date >= latest_swap
                            ]
                            if not post_swap:
                                if (month_end - latest_swap).days >= deadline_days:
                                    reasons.append("IRS-6.06-SWAP-DECLARATION-30D")
                            else:
                                sd = post_swap[0]
                                if (sd.submitted_date - latest_swap).days > deadline_days:
                                    reasons.append("IRS-6.06-SWAP-DECLARATION-30D")

                        vnorm = (latest_decl.vin or "").strip().upper()
                        std_basis = (
                            q_cent(latest_decl.first_year_standard_auto_cost)
                            if latest_decl.first_year_standard_auto_cost is not None
                            else vin_first_std_cost.get(vnorm, std_cost)
                        )
                        min_emp_cost = q_cent(std_basis * Decimal(str(rules["min_employee_vehicle_cost_pct"])))
                        emp_cost_basis = q_cent(
                            latest_decl.cost_as_new
                            if latest_decl.cost_as_new is not None
                            else latest_decl.purchase_or_cap_cost
                        )
                        if emp_cost_basis < min_emp_cost:
                            reasons.append("IRS-6.05-MIN-EMP-COST")
                        if (year - latest_decl.model_year) > program.retention_years:
                            reasons.append("IRS-6.05-RETENTION-PERIOD")
                        if not latest_decl.insurance_limits_verified:
                            reasons.append("IRS-6.05-INSURANCE-LIMITS")
                        if not latest_decl.no_prohibited_depreciation_attested:
                            reasons.append("IRS-6.06-ATTESTATION-MISSING")
                        if latest_decl.policy_expiration_date is not None and latest_decl.policy_expiration_date < month_end:
                            reasons.append("IRS-6.05-INSURANCE-LAPSE")

                    rate = calculate_driver_rate(program, eff_emp, store)
                    day_frac = Decimal(active_days) / Decimal(days_in_month)
                    fixed_paid = q_cent(rate.breakdown.monthly_fixed_payment * day_frac)
                    dep_in_fixed = q_cent(
                        (rate.breakdown.annual_depreciation / Decimal("12"))
                        * rate.breakdown.effective_business_use_pct
                        * day_frac
                    )

                    emp_valid_trips = valid_by_emp.get(eid, [])
                    sub_miles = q_cent(sum((t.miles for t in emp_valid_trips), Decimal("0.00")))
                    variable_paid = q_cent(sub_miles * rate.breakdown.variable_rate_per_mile)

                    prior_info = ytd_prior.get(
                        eid,
                        {
                            "miles": Decimal("0.00"),
                            "base_favr": Decimal("0.00"),
                            "irs_cap": Decimal("0.00"),
                            "tax_free": Decimal("0.00"),
                            "taxable_excess": Decimal("0.00"),
                        },
                    )
                    high_mileage_paid = Decimal("0.00")
                    if program.optional_high_mileage_rate > Decimal("0") and program.high_mileage_threshold is not None:
                        thresh = Decimal(program.high_mileage_threshold)
                        prev_over = max(Decimal("0.00"), prior_info["miles"] - thresh)
                        curr_over = max(Decimal("0.00"), (prior_info["miles"] + sub_miles) - thresh)
                        high_mileage_paid = q_cent((curr_over - prev_over) * program.optional_high_mileage_rate)

                    irs_cap = Decimal("0.00")
                    for t in emp_valid_trips:
                        irs_cap += t.miles * store.get_irs_standard_mileage_rate(year, t.trip_date)
                    irs_cap = q_cent(irs_cap)

                    true_up = claims_by_emp.get(eid, Decimal("0.00"))
                    auto_healed_amt = Decimal("0.00")
                    if auto_heal_strict_state_floor:
                        strict_info = (
                            store.get_strict_indemnification_info(eff_emp.residence.state)
                            or store.get_strict_indemnification_info(eff_emp.driving_territory.state)
                        )
                        if strict_info is not None:
                            month_fixed_floor = q_cent(
                                (rate.breakdown.total_annual_fixed_cost / Decimal("12"))
                                * rate.breakdown.raw_business_use_pct
                                * day_frac
                            )
                            month_var_floor = q_cent(sub_miles * rate.breakdown.variable_rate_per_mile)
                            floor_total = q_cent(month_fixed_floor + month_var_floor)
                            current_payout = q_cent(fixed_paid + variable_paid + true_up)
                            if floor_total > current_payout:
                                auto_healed_amt = q_cent(floor_total - current_payout)
                                true_up = q_cent(true_up + auto_healed_amt)

                    annual_cliff_failed = False
                    if month == 12:
                        _, _, yr_proration = compute_coverage_proration(eff_emp, year)
                        req_yr_miles = q_cent(
                            max(
                                Decimal(str(rules["min_annual_business_miles"])),
                                Decimal(str(rules["min_program_mileage_pct"])) * Decimal(program.projected_annual_business_miles),
                            )
                            * yr_proration
                        )
                        ytd_miles_total = prior_info["miles"] + sub_miles
                        if ytd_miles_total < req_yr_miles:
                            reasons.append("IRS-6.05-MIN-MILEAGE-ANNUAL")
                            annual_cliff_failed = True

                    if payment_held_pending:
                        fixed_paid = Decimal("0.00")
                        variable_paid = Decimal("0.00")
                        high_mileage_paid = Decimal("0.00")
                        dep_in_fixed = Decimal("0.00")
                        reasons.append("POLICY-HOLD-PENDING-INSURANCE-REVIEW")

                    candidate_rows.append(
                        {
                            "employee": eff_emp,
                            "active_days": active_days,
                            "sub_miles": sub_miles,
                            "fixed_paid": fixed_paid,
                            "variable_paid": variable_paid,
                            "high_mileage_paid": high_mileage_paid,
                            "true_up": true_up,
                            "irs_cap": irs_cap,
                            "dep_in_fixed": dep_in_fixed,
                            "prior_info": prior_info,
                            "reasons": reasons,
                            "annual_cliff_failed": annual_cliff_failed,
                            "auto_healed_amt": auto_healed_amt,
                        }
                    )

                per_profile_batches.append(
                    {
                        "pid": pid,
                        "program": program,
                        "std_cost": std_cost,
                        "chosen_basis": chosen_basis,
                        "min_statutory_bound": min_statutory_bound,
                        "max_local_std": max_local_std,
                        "candidate_rows": candidate_rows,
                    }
                )

            # Separate §6.05(1) payor-wide simultaneous 5-employee floor from §6.05(2) per-profile management majority
            all_qualifying_intervals: list[tuple[date, date]] = []
            month_sample_dates: set[date] = {month_start, month_end}
            for batch in per_profile_batches:
                for r in batch["candidate_rows"]:
                    if r["reasons"]:
                        continue
                    e = r["employee"]
                    s = max(month_start, e.hire_date)
                    en = min(month_end, e.termination_date) if e.termination_date else month_end
                    if s <= en:
                        all_qualifying_intervals.append((s, en))
                        month_sample_dates.add(s)
                        month_sample_dates.add(en)
                        if s > month_start:
                            month_sample_dates.add(s - timedelta(days=1))
                        if en < month_end:
                            month_sample_dates.add(en + timedelta(days=1))

            sorted_month_dates = sorted(month_sample_dates)
            min_sim_payor = (
                min(
                    sum(1 for s, en in all_qualifying_intervals if s <= d <= en)
                    for d in sorted_month_dates
                )
                if all_qualifying_intervals
                else 0
            )
            payor_floor_ok = (not prior_year_payor_failed) and (min_sim_payor >= int(rules["min_employees"]))
            reclaimed_prior_periods = False

            for batch in per_profile_batches:
                pid = batch["pid"]
                program = batch["program"]
                std_cost = batch["std_cost"]
                chosen_basis = batch["chosen_basis"]
                min_statutory_bound = batch["min_statutory_bound"]
                max_local_std = batch["max_local_std"]
                candidate_rows = batch["candidate_rows"]

                qualifying = [r for r in candidate_rows if not r["reasons"]]
                prof_intervals = [
                    (
                        r["employee"],
                        max(month_start, r["employee"].hire_date),
                        min(month_end, r["employee"].termination_date) if r["employee"].termination_date else month_end,
                    )
                    for r in qualifying
                ]
                mgmt_ok = True
                for d in sorted_month_dates:
                    act_prof = [emp for emp, s, en in prof_intervals if s <= d <= en]
                    if act_prof and sum(1 for emp in act_prof if emp.is_management) * 2 > len(act_prof):
                        mgmt_ok = False
                        break

                max_irs_cost = store.get_max_standard_auto_cost(year)
                prof_ok = (
                    payor_floor_ok
                    and (pid not in prior_failed_profiles)
                    and len(qualifying) > 0
                    and mgmt_ok
                    and chosen_basis <= min_statutory_bound
                    and std_cost <= max_irs_cost
                    and max_local_std <= max_irs_cost
                    and program.retention_years >= int(rules["min_retention_years"])
                )
                profile_verdicts[pid] = prof_ok
                all_profiles_compliant = all_profiles_compliant and prof_ok
                total_qualifying += len(qualifying)

                for row in candidate_rows:
                    emp = row["employee"]
                    if row["auto_healed_amt"] > Decimal("0.00"):
                        tot_auto_healed = q_cent(tot_auto_healed + row["auto_healed_amt"])
                        auto_healed_count += 1
                    reasons = list(row["reasons"])
                    if not prof_ok and not reasons:
                        reasons.append(
                            "IRS-6.01-PRIOR-PERIOD-PLAN-DISQUALIFIED"
                            if prior_year_payor_failed
                            else "IRS-6.01-PLAN-DISQUALIFIED"
                        )

                    emp_ok = prof_ok and (len(reasons) == 0)
                    base_favr = q_cent(row["fixed_paid"] + row["variable_paid"])
                    true_up = row["true_up"]
                    high_pay = row["high_mileage_paid"]
                    irs_cap = row["irs_cap"]
                    prior_info = row["prior_info"]

                    if emp_ok:
                        tax_free = q_cent(base_favr + true_up)
                        taxable_excess = Decimal("0.00")
                    elif (month == 12 and row["annual_cliff_failed"]) or (
                        not prof_ok and prior_had_compliant and prior_info["tax_free"] > Decimal("0.00")
                    ):
                        ytd_base = q_cent(prior_info["base_favr"] + base_favr)
                        ytd_cap = q_cent(prior_info["irs_cap"] + irs_cap)
                        target_ytd_excess = q_cent(max(Decimal("0.00"), ytd_base - ytd_cap))
                        taxable_excess = q_cent(target_ytd_excess - prior_info["taxable_excess"])
                        tax_free = q_cent(base_favr + true_up - taxable_excess)
                        period_only_excess = q_cent(max(Decimal("0.00"), base_favr - min(base_favr, irs_cap)))
                        if taxable_excess > period_only_excess:
                            reclaimed_prior_periods = True
                    else:
                        tax_free_base = min(base_favr, irs_cap)
                        tax_free = q_cent(tax_free_base + true_up)
                        taxable_excess = q_cent(max(Decimal("0.00"), base_favr - tax_free_base))

                    emp_adj = adj_by_emp.get(emp.employee_id)
                    if emp_adj is not None:
                        true_up = q_cent(true_up + emp_adj["true_up"])
                        tax_free = q_cent(tax_free + emp_adj["tax_free"] + emp_adj["true_up"])
                        taxable_excess = q_cent(taxable_excess + emp_adj["taxable"])

                    total_taxable_emp = q_cent(high_pay + taxable_excess)
                    fica = q_cent(max(Decimal("0.00"), total_taxable_emp) * EMPLOYER_FICA_RATE)

                    tot_tax_free = q_cent(tot_tax_free + tax_free)
                    tot_taxable = q_cent(tot_taxable + total_taxable_emp)
                    tot_true_up = q_cent(tot_true_up + true_up)
                    tot_fica = q_cent(tot_fica + fica)

                    stored_emp_name = f"[ENC:{emp.employee_id}]" if self.pii_vault is not None else emp.name
                    line_items.append(
                        {
                            "period_ym": period_ym,
                            "employee_id": emp.employee_id,
                            "employee_name": stored_emp_name,
                            "state": emp.residence.state,
                            "active_days": row["active_days"],
                            "days_in_month": days_in_month,
                            "substantiated_miles": str(row["sub_miles"]),
                            "fixed_paid": str(row["fixed_paid"]),
                            "variable_paid": str(row["variable_paid"]),
                            "high_mileage_paid": str(high_pay),
                            "ca_2802_true_up": str(true_up),
                            "irs_standard_cap": str(irs_cap),
                            "tax_free_reimbursement": str(tax_free),
                            "taxable_high_mileage_wages": str(high_pay),
                            "taxable_noncompliant_excess": str(taxable_excess),
                            "employer_fica_tax": str(fica),
                            "depreciation_in_fixed": str(row["dep_in_fixed"]),
                            "compliant": 1 if emp_ok else 0,
                            "reasons_json": json.dumps(reasons),
                        }
                    )

            # Year-end & mid-year plan-disqualification reconciliation for separated employees who left earlier (#2, #6)
            emp_lookup = {e.employee_id: e for e in all_employees}
            sep_handled: set[str] = set()
            if month == 12 or (not all_profiles_compliant and prior_had_compliant):
                default_prog = programs_by_pid[program_ids[0]]
                for eid, prior_info in sorted(ytd_prior.items()):
                    if eid in emp_ids_seen or eid not in emp_lookup:
                        continue
                    raw_emp = emp_lookup[eid]
                    if use_profile_filter and raw_emp.program_id not in programs_by_pid:
                        continue
                    prog_sep = programs_by_pid.get(raw_emp.program_id) or default_prog
                    assert prog_sep is not None
                    eff_sep = raw_emp.model_copy(deep=True)
                    for ev in events_by_emp.get(eid, []):
                        if ev["event_type"] == "termination":
                            eff_sep.termination_date = date.fromisoformat(ev["payload"]["termination_date"])
                    _, _, yr_proration = compute_coverage_proration(eff_sep, year)
                    if yr_proration <= Decimal("0.0000"):
                        continue
                    req_yr_miles = q_cent(
                        max(
                            Decimal(str(rules["min_annual_business_miles"])),
                            Decimal(str(rules["min_program_mileage_pct"])) * Decimal(prog_sep.projected_annual_business_miles),
                        )
                        * yr_proration
                    )
                    sep_mileage_failed = (month == 12 and prior_info["miles"] < req_yr_miles)
                    sep_plan_disq = not profile_verdicts.get(raw_emp.program_id, all_profiles_compliant)
                    if sep_mileage_failed or sep_plan_disq:
                        ytd_base = prior_info["base_favr"]
                        ytd_cap = prior_info["irs_cap"]
                        target_ytd_excess = q_cent(max(Decimal("0.00"), ytd_base - ytd_cap))
                        reclass_excess = q_cent(target_ytd_excess - prior_info["taxable_excess"])
                        if reclass_excess != Decimal("0.00") or eid in adj_by_emp:
                            if reclass_excess > Decimal("0.00"):
                                reclaimed_prior_periods = True
                            sep_handled.add(eid)
                            emp_adj = adj_by_emp.get(eid, {"tax_free": Decimal("0.00"), "taxable": Decimal("0.00"), "true_up": Decimal("0.00")})
                            true_up = emp_adj["true_up"]
                            taxable_excess = q_cent(reclass_excess + emp_adj["taxable"])
                            tax_free = q_cent(-reclass_excess + emp_adj["tax_free"] + emp_adj["true_up"])
                            fica = q_cent(max(Decimal("0.00"), taxable_excess) * EMPLOYER_FICA_RATE)
                            tot_tax_free = q_cent(tot_tax_free + tax_free)
                            tot_taxable = q_cent(tot_taxable + taxable_excess)
                            tot_true_up = q_cent(tot_true_up + true_up)
                            tot_fica = q_cent(tot_fica + fica)
                            stored_emp_name = f"[ENC:{eff_sep.employee_id}]" if self.pii_vault is not None else eff_sep.name
                            sep_reason = (
                                "IRS-6.05-MIN-MILEAGE-ANNUAL-SEPARATED"
                                if sep_mileage_failed
                                else "IRS-6.01-PLAN-DISQUALIFIED-SEPARATED"
                            )
                            line_items.append(
                                {
                                    "period_ym": period_ym,
                                    "employee_id": eid,
                                    "employee_name": stored_emp_name,
                                    "state": eff_sep.residence.state,
                                    "active_days": 0,
                                    "days_in_month": days_in_month,
                                    "substantiated_miles": "0.00",
                                    "fixed_paid": "0.00",
                                    "variable_paid": "0.00",
                                    "high_mileage_paid": "0.00",
                                    "ca_2802_true_up": str(true_up),
                                    "irs_standard_cap": "0.00",
                                    "tax_free_reimbursement": str(tax_free),
                                    "taxable_high_mileage_wages": "0.00",
                                    "taxable_noncompliant_excess": str(taxable_excess),
                                    "employer_fica_tax": str(fica),
                                    "depreciation_in_fixed": "0.00",
                                    "compliant": 0,
                                    "reasons_json": json.dumps([sep_reason]),
                                }
                            )

            # Also apply any prior-period adjustments for terminated/inactive employees not active this month
            for eid, emp_adj in sorted(adj_by_emp.items()):
                if eid in emp_ids_seen or eid in sep_handled or eid not in emp_lookup:
                    continue
                emp = emp_lookup[eid]
                true_up = emp_adj["true_up"]
                tax_free = q_cent(emp_adj["tax_free"] + emp_adj["true_up"])
                taxable_excess = emp_adj["taxable"]
                fica = q_cent(max(Decimal("0.00"), taxable_excess) * EMPLOYER_FICA_RATE)
                tot_tax_free = q_cent(tot_tax_free + tax_free)
                tot_taxable = q_cent(tot_taxable + taxable_excess)
                tot_true_up = q_cent(tot_true_up + true_up)
                tot_fica = q_cent(tot_fica + fica)
                stored_emp_name = f"[ENC:{emp.employee_id}]" if self.pii_vault is not None else emp.name
                line_items.append(
                    {
                        "period_ym": period_ym,
                        "employee_id": eid,
                        "employee_name": stored_emp_name,
                        "state": emp.residence.state,
                        "active_days": 0,
                        "days_in_month": days_in_month,
                        "substantiated_miles": "0.00",
                        "fixed_paid": "0.00",
                        "variable_paid": "0.00",
                        "high_mileage_paid": "0.00",
                        "ca_2802_true_up": str(true_up),
                        "irs_standard_cap": "0.00",
                        "tax_free_reimbursement": str(tax_free),
                        "taxable_high_mileage_wages": "0.00",
                        "taxable_noncompliant_excess": str(taxable_excess),
                        "employer_fica_tax": str(fica),
                        "depreciation_in_fixed": "0.00",
                        "compliant": 1,
                        "reasons_json": json.dumps(["PRIOR-PERIOD-ADJUSTMENT"]),
                    }
                )

            line_items.sort(key=lambda item: item["employee_id"])

            seal_payload = json.dumps(
                {
                    "period_ym": period_ym,
                    "snapshot_sha256": store.manifest_sha256,
                    "items": line_items,
                },
                sort_keys=True,
            )
            seal_sha256 = hashlib.sha256(seal_payload.encode("utf-8")).hexdigest()

            policy_snapshot_json = json.dumps(
                {
                    "programs": {
                        pid: p.model_dump(mode="json")
                        for pid, p in programs_by_pid.items()
                        if p is not None
                    },
                    "payor_floor_ok": payor_floor_ok,
                    "profile_verdicts": profile_verdicts,
                    "hold_payment_on_pending_review": hold_payment_on_pending_review,
                },
                sort_keys=True,
            )

            prior_quarters_affected = (
                sorted(
                    {
                        ((int(p.split("-")[1]) - 1) // 3) + 1
                        for p in closed_year_set
                        if p < period_ym and (((int(p.split("-")[1]) - 1) // 3) + 1) < quarter
                    }
                )
                if reclaimed_prior_periods
                else []
            )

            if not dry_run:
                try:
                    conn.execute(
                        """
                        INSERT INTO period_closes (
                            period_ym, tax_year, quarter, snapshot_id, snapshot_sha256,
                            plan_compliant, qualifying_count, total_tax_free, total_taxable_wages,
                            total_true_up, total_employer_fica, seal_sha256, policy_snapshot_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            period_ym,
                            year,
                            quarter,
                            store.snapshot_id,
                            store.manifest_sha256,
                            1 if all_profiles_compliant else 0,
                            total_qualifying,
                            str(tot_tax_free),
                            str(tot_taxable),
                            str(tot_true_up),
                            str(tot_fica),
                            seal_sha256,
                            policy_snapshot_json,
                        ),
                    )
                except DatabaseIntegrityError as exc:
                    raise PeriodAlreadyClosedError(f"Period {period_ym} is already closed and sealed.") from exc
                line_item_rows = [
                    (
                        item["period_ym"],
                        item["employee_id"],
                        item["employee_name"],
                        item["state"],
                        item["active_days"],
                        item["days_in_month"],
                        item["substantiated_miles"],
                        item["fixed_paid"],
                        item["variable_paid"],
                        item["high_mileage_paid"],
                        item["ca_2802_true_up"],
                        item["irs_standard_cap"],
                        item["tax_free_reimbursement"],
                        item["taxable_high_mileage_wages"],
                        item["taxable_noncompliant_excess"],
                        item["employer_fica_tax"],
                        item["depreciation_in_fixed"],
                        item["compliant"],
                        item["reasons_json"],
                    )
                    for item in line_items
                ]
                conn.executemany(
                    """
                    INSERT INTO period_line_items (
                        period_ym, employee_id, employee_name, state, active_days, days_in_month,
                        substantiated_miles, fixed_paid, variable_paid, high_mileage_paid,
                        ca_2802_true_up, irs_standard_cap, tax_free_reimbursement,
                        taxable_high_mileage_wages, taxable_noncompliant_excess,
                        employer_fica_tax, depreciation_in_fixed, compliant, reasons_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    line_item_rows,
                )

        res = {
            "period_ym": period_ym,
            "tax_year": year,
            "quarter": quarter,
            "dry_run": dry_run,
            "plan_compliant": all_profiles_compliant,
            "profile_verdicts": profile_verdicts,
            "qualifying_count": total_qualifying,
            "total_employees": len(line_items),
            "total_tax_free": str(tot_tax_free),
            "total_taxable_wages": str(tot_taxable),
            "total_true_up": str(tot_true_up),
            "total_auto_healed_2802": str(tot_auto_healed),
            "auto_healed_count": auto_healed_count,
            "total_employer_fica": str(tot_fica),
            "seal_sha256": seal_sha256,
            "hold_payment_on_pending_review": hold_payment_on_pending_review,
            "prior_quarters_affected": prior_quarters_affected,
            "form_941x_recommended": bool(prior_quarters_affected),
        }
        if dry_run:
            res["line_items"] = self._hydrate_employee_names([dict(li) for li in line_items])
        return res

    def _hydrate_employee_names(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not rows or not any(str(r.get("employee_name", "")).startswith("[ENC:") for r in rows):
            return rows
        name_map = {e.employee_id: e.name for e in self.list_employees()}
        for r in rows:
            if str(r.get("employee_name", "")).startswith("[ENC:") and r["employee_id"] in name_map:
                r["employee_name"] = name_map[r["employee_id"]]
        return rows

    def get_period_line_items(self, period_ym: str) -> list[dict[str, Any]]:
        period_ym = canonical_period_ym(period_ym)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM period_line_items WHERE period_ym = ? ORDER BY employee_id",
                (period_ym,),
            ).fetchall()
        return self._hydrate_employee_names([dict(r) for r in rows])

    def quarterly_941_summary(self, tax_year: int, quarter: int) -> dict[str, Any]:
        """Aggregate closed months in a calendar quarter for Form 941 payroll reporting."""
        with self._connect() as conn:
            closes = conn.execute(
                "SELECT * FROM period_closes WHERE tax_year = ? AND quarter = ? ORDER BY period_ym",
                (tax_year, quarter),
            ).fetchall()
        tot_tf = q_cent(sum((Decimal(c["total_tax_free"]) for c in closes), Decimal("0.00")))
        tot_tx = q_cent(sum((Decimal(c["total_taxable_wages"]) for c in closes), Decimal("0.00")))
        tot_tu = q_cent(sum((Decimal(c["total_true_up"]) for c in closes), Decimal("0.00")))
        tot_fica = q_cent(sum((Decimal(c["total_employer_fica"]) for c in closes), Decimal("0.00")))
        return {
            "tax_year": tax_year,
            "quarter": quarter,
            "months_closed": [c["period_ym"] for c in closes],
            "total_tax_free_reimbursements": str(tot_tf),
            "total_taxable_wages_941": str(tot_tx),
            "total_ca_2802_true_up": str(tot_tu),
            "total_employer_fica": str(tot_fica),
        }

    @staticmethod
    def _build_cadence_installments(
        tax_year: int,
        erows: list[Any],
        cadence: str,
        emp: Employee | None,
        first_pay_date: date | None = None,
    ) -> list[dict[str, Any]]:
        """Build dated fixed/depreciation installments paid inside `tax_year`."""
        paid, _boundary = FavrLedger._split_cadence_installments(
            tax_year, erows, cadence, emp, first_pay_date=first_pay_date
        )
        return paid

    @staticmethod
    def _split_cadence_installments(
        tax_year: int,
        erows: list[Any],
        cadence: str,
        emp: Employee | None,
        first_pay_date: date | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        """Build dated fixed/depreciation installments and any year-boundary carryover accrual."""
        if cadence == "quarterly":
            q_buckets: dict[int, list[Any]] = {}
            for r in erows:
                _, m_s = canonical_period_ym(str(r["period_ym"])).split("-")
                q_idx = ((int(m_s) - 1) // 3) + 1
                q_buckets.setdefault(q_idx, []).append(r)
            q_out: list[dict[str, Any]] = []
            for q_idx, qrows in sorted(q_buckets.items()):
                q_end_m = q_idx * 3
                q_pay_dt = date(tax_year, q_end_m, calendar.monthrange(tax_year, q_end_m)[1]).isoformat()
                q_fixed = q_cent(sum((Decimal(x["fixed_paid"]) for x in qrows), Decimal("0.00")))
                q_dep = q_cent(sum((Decimal(x["depreciation_in_fixed"]) for x in qrows), Decimal("0.00")))
                q_act = sum(int(x["active_days"]) for x in qrows)
                q_dim = sum(int(x["days_in_month"]) for x in qrows)
                q_out.append(
                    {
                        "period_ym": f"{tax_year:04d}-Q{q_idx}",
                        "cadence": "quarterly",
                        "payment_date": q_pay_dt,
                        "active_days": q_act,
                        "days_in_month": q_dim,
                        "fixed_paid": str(q_fixed),
                        "depreciation_in_fixed": str(q_dep),
                    }
                )
            return q_out, None

        # Anchor biweekly (14d) / weekly (7d) calendar periods cleanly across months & year boundary
        if cadence in {"biweekly", "weekly"}:
            step_days = 14 if cadence == "biweekly" else 7
            default_anchor = date(tax_year, 1, 14) if cadence == "biweekly" else date(tax_year, 1, 7)
            anchor = first_pay_date or default_anchor
            yr_start = date(tax_year, 1, 1)
            yr_end = date(tax_year, 12, 31)

            # Find earliest period end whose period overlaps [yr_start, yr_end]
            p_end = anchor
            while p_end >= yr_start:
                p_end -= timedelta(days=step_days)
            while p_end < yr_start:
                p_end += timedelta(days=step_days)

            raw_periods: list[tuple[date, date, date]] = []
            while True:
                p_start = p_end - timedelta(days=step_days - 1)
                if p_start > yr_end:
                    break
                raw_periods.append((p_start, p_end, p_end))
                p_end += timedelta(days=step_days)

            schedule_by_pay_date: dict[str, dict[str, Any]] = {}
            for r in erows:
                pym = canonical_period_ym(str(r["period_ym"]))
                y_s, m_s = pym.split("-")
                y_i, m_i = int(y_s), int(m_s)
                dim = int(r["days_in_month"])
                act_days = int(r["active_days"])
                m_fixed = q_cent(r["fixed_paid"])
                m_dep = q_cent(r["depreciation_in_fixed"])
                if act_days <= 0:
                    if m_fixed != Decimal("0.00") or m_dep != Decimal("0.00"):
                        m_dt = date(y_i, m_i, dim).isoformat()
                        cur_e = schedule_by_pay_date.get(m_dt)
                        if cur_e is None:
                            schedule_by_pay_date[m_dt] = {
                                "period_ym": pym,
                                "period_start": date(y_i, m_i, 1).isoformat(),
                                "period_end": m_dt,
                                "cadence": cadence,
                                "payment_date": m_dt,
                                "active_days": 0,
                                "days_in_month": dim,
                                "source_months": [pym],
                                "fixed_paid": str(m_fixed),
                                "depreciation_in_fixed": str(m_dep),
                            }
                        else:
                            cur_e["fixed_paid"] = str(q_cent(Decimal(cur_e["fixed_paid"]) + m_fixed))
                            cur_e["depreciation_in_fixed"] = str(q_cent(Decimal(cur_e["depreciation_in_fixed"]) + m_dep))
                            if pym not in cur_e["source_months"]:
                                cur_e["source_months"].append(pym)
                    continue

                m_start = date(y_i, m_i, 1)
                m_end = date(y_i, m_i, dim)
                act_start = max(m_start, emp.hire_date) if emp is not None else m_start
                if act_start > m_end:
                    act_start = m_start
                act_end = min(m_end, act_start + timedelta(days=act_days - 1))
                if emp is not None and emp.termination_date is not None and emp.termination_date < m_end:
                    act_end = min(m_end, emp.termination_date)
                    act_start = max(m_start, act_end - timedelta(days=act_days - 1))

                overlaps: list[tuple[date, date, date, int]] = []
                for ps, pe, pdt in raw_periods:
                    os_d = max(act_start, ps)
                    oe_d = min(act_end, pe)
                    if os_d <= oe_d:
                        overlaps.append((ps, pe, pdt, (oe_d - os_d).days + 1))

                tot_ov = sum(x[3] for x in overlaps) or 1
                rem_fixed = m_fixed
                rem_dep = m_dep
                for idx_o, (ps, pe, pdt, odays) in enumerate(overlaps):
                    if idx_o == len(overlaps) - 1:
                        part_fixed = rem_fixed
                        part_dep = rem_dep
                    else:
                        frac = Decimal(odays) / Decimal(tot_ov)
                        part_fixed = q_cent(m_fixed * frac)
                        part_dep = q_cent(m_dep * frac)
                        rem_fixed = q_cent(rem_fixed - part_fixed)
                        rem_dep = q_cent(rem_dep - part_dep)
                    k = pdt.isoformat()
                    if k in schedule_by_pay_date:
                        cur_e = schedule_by_pay_date[k]
                        cur_e["active_days"] += odays
                        cur_e["fixed_paid"] = str(q_cent(Decimal(cur_e["fixed_paid"]) + part_fixed))
                        cur_e["depreciation_in_fixed"] = str(q_cent(Decimal(cur_e["depreciation_in_fixed"]) + part_dep))
                        if pym not in cur_e["source_months"]:
                            cur_e["source_months"].append(pym)
                        cur_e["period_ym"] = (
                            cur_e["source_months"][0]
                            if len(cur_e["source_months"]) == 1
                            else f"{cur_e['source_months'][0]}..{cur_e['source_months'][-1]}"
                        )
                    else:
                        schedule_by_pay_date[k] = {
                            "period_ym": pym,
                            "period_start": ps.isoformat(),
                            "period_end": pe.isoformat(),
                            "cadence": cadence,
                            "payment_date": k,
                            "active_days": odays,
                            "days_in_month": step_days,
                            "source_months": [pym],
                            "fixed_paid": str(part_fixed),
                            "depreciation_in_fixed": str(part_dep),
                        }

            in_year: list[dict[str, Any]] = []
            next_year_carryover: dict[str, Any] | None = None
            for k in sorted(schedule_by_pay_date.keys()):
                item = schedule_by_pay_date[k]
                pay_dt = date.fromisoformat(item["payment_date"])
                if pay_dt.year == tax_year:
                    in_year.append(item)
                elif pay_dt.year > tax_year:
                    if next_year_carryover is None:
                        next_year_carryover = item
                    else:
                        next_year_carryover["active_days"] += int(item["active_days"])
                        next_year_carryover["fixed_paid"] = str(
                            q_cent(Decimal(next_year_carryover["fixed_paid"]) + Decimal(item["fixed_paid"]))
                        )
                        next_year_carryover["depreciation_in_fixed"] = str(
                            q_cent(Decimal(next_year_carryover["depreciation_in_fixed"]) + Decimal(item["depreciation_in_fixed"]))
                        )
            return in_year, next_year_carryover

        if cadence == "semi_monthly":
            sm_out: list[dict[str, Any]] = []
            for r in erows:
                pym = canonical_period_ym(str(r["period_ym"]))
                y_s, m_s = pym.split("-")
                y_i, m_i = int(y_s), int(m_s)
                dim = int(r["days_in_month"])
                m_fixed = q_cent(r["fixed_paid"])
                m_dep = q_cent(r["depreciation_in_fixed"])
                act_days = int(r["active_days"])
                half1_f = q_cent(m_fixed / Decimal("2"))
                half2_f = q_cent(m_fixed - half1_f)
                half1_d = q_cent(m_dep / Decimal("2"))
                half2_d = q_cent(m_dep - half1_d)
                sm_out.append(
                    {
                        "period_ym": pym,
                        "cadence": "semi_monthly",
                        "payment_date": date(y_i, m_i, 15).isoformat(),
                        "active_days": act_days // 2,
                        "days_in_month": 15,
                        "fixed_paid": str(half1_f),
                        "depreciation_in_fixed": str(half1_d),
                    }
                )
                sm_out.append(
                    {
                        "period_ym": pym,
                        "cadence": "semi_monthly",
                        "payment_date": date(y_i, m_i, dim).isoformat(),
                        "active_days": act_days - (act_days // 2),
                        "days_in_month": dim - 15,
                        "fixed_paid": str(half2_f),
                        "depreciation_in_fixed": str(half2_d),
                    }
                )
            return sm_out, None

        # Default monthly
        m_out: list[dict[str, Any]] = []
        for r in erows:
            pym = canonical_period_ym(str(r["period_ym"]))
            y_s, m_s = pym.split("-")
            dim = int(r["days_in_month"])
            m_out.append(
                {
                    "period_ym": pym,
                    "cadence": "monthly",
                    "payment_date": date(int(y_s), int(m_s), dim).isoformat(),
                    "active_days": int(r["active_days"]),
                    "days_in_month": dim,
                    "fixed_paid": str(r["fixed_paid"]),
                    "depreciation_in_fixed": str(r["depreciation_in_fixed"]),
                }
            )
        return m_out, None

    def annual_w2_summary(self, tax_year: int) -> list[dict[str, Any]]:
        """Compute annual Form W-2 Box 12 Code L and Box 1/3/5 taxable totals per employee."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM period_line_items
                WHERE period_ym LIKE ?
                ORDER BY employee_id, period_ym
                """,
                (f"{tax_year:04d}-%",),
            ).fetchall()
            prog_rows = conn.execute("SELECT program_id, config_json FROM programs").fetchall()

        progs_map: dict[str, FavrProgramConfig] = {
            str(pr["program_id"]): FavrProgramConfig.model_validate_json(pr["config_json"])
            for pr in prog_rows
        }
        emps_map: dict[str, Employee] = {e.employee_id: e for e in self.list_employees()}

        grouped: dict[str, list[Any]] = {}
        for r in rows:
            grouped.setdefault(r["employee_id"], []).append(r)

        out: list[dict[str, Any]] = []
        for eid, erows in sorted(grouped.items()):
            miles = q_cent(sum((Decimal(r["substantiated_miles"]) for r in erows), Decimal("0.00")))
            fixed = q_cent(sum((Decimal(r["fixed_paid"]) for r in erows), Decimal("0.00")))
            var = q_cent(sum((Decimal(r["variable_paid"]) for r in erows), Decimal("0.00")))
            high = q_cent(sum((Decimal(r["high_mileage_paid"]) for r in erows), Decimal("0.00")))
            true_up = q_cent(sum((Decimal(r["ca_2802_true_up"]) for r in erows), Decimal("0.00")))
            tax_free = q_cent(sum((Decimal(r["tax_free_reimbursement"]) for r in erows), Decimal("0.00")))
            taxable_high = q_cent(sum((Decimal(r["taxable_high_mileage_wages"]) for r in erows), Decimal("0.00")))
            taxable_excess = q_cent(sum((Decimal(r["taxable_noncompliant_excess"]) for r in erows), Decimal("0.00")))
            taxable_total = q_cent(taxable_high + taxable_excess)
            fica = q_cent(sum((Decimal(r["employer_fica_tax"]) for r in erows), Decimal("0.00")))
            dep = q_cent(sum((Decimal(r["depreciation_in_fixed"]) for r in erows), Decimal("0.00")))
            total_paid = q_cent(fixed + var + high + true_up)
            # 2026 IRS Form W-2 / W-3 Code L instructions: report nontaxable portion in Box 12 Code L
            # ONLY when reimbursement exceeded the substantiated / accountable-plan limit (taxable > 0).
            box_12l_reportable = tax_free if taxable_total > Decimal("0.00") else Decimal("0.00")
            emp_obj = emps_map.get(eid)
            prog_obj = progs_map.get(emp_obj.program_id if emp_obj else "MAIN") or (
                next(iter(progs_map.values()), None)
            )
            cadence = prog_obj.payment_cadence if prog_obj is not None else "monthly"
            first_pay_dt = prog_obj.first_pay_date if prog_obj is not None else None
            dep_schedule, boundary_accrual = self._split_cadence_installments(
                tax_year, erows, cadence, emp_obj, first_pay_date=first_pay_dt
            )
            paid_in_year_fixed = q_cent(sum((Decimal(s["fixed_paid"]) for s in dep_schedule), Decimal("0.00")))
            paid_in_year_dep = q_cent(sum((Decimal(s["depreciation_in_fixed"]) for s in dep_schedule), Decimal("0.00")))

            out.append(
                {
                    "employee_id": eid,
                    "employee_name": erows[-1]["employee_name"],
                    "state": erows[-1]["state"],
                    "months_active": len(erows),
                    "total_substantiated_miles": str(miles),
                    "annual_fixed_paid": str(fixed),
                    "annual_variable_paid": str(var),
                    "annual_high_mileage_paid": str(high),
                    "annual_ca_2802_true_up": str(true_up),
                    "annual_total_paid": str(total_paid),
                    "annual_nontaxable_reimbursement": str(tax_free),
                    "w2_box_12_code_l_nontaxable": str(box_12l_reportable),
                    "w2_box_1_3_5_taxable": str(taxable_total),
                    "taxable_high_mileage_wages": str(taxable_high),
                    "taxable_noncompliant_excess": str(taxable_excess),
                    "employer_fica_tax": str(fica),
                    "annual_depreciation_in_fixed": str(dep),
                    "tax_year_paid_fixed_total": str(paid_in_year_fixed),
                    "tax_year_paid_depreciation_total": str(paid_in_year_dep),
                    "next_year_pay_boundary_accrual": boundary_accrual,
                    "period_depreciation_schedule": dep_schedule,
                }
            )
        return self._hydrate_employee_names(out)

    def list_employees(self) -> list[Employee]:
        with self._connect() as conn:
            rows = conn.execute("SELECT employee_id, employee_json FROM employees ORDER BY employee_id").fetchall()
        return [
            Employee.model_validate_json(self._unseal_text(r["employee_json"], aad=f"employee:{r['employee_id']}"))
            for r in rows
        ]

    def list_declarations(self, employee_id: str | None = None) -> list[VehicleDeclaration]:
        with self._connect() as conn:
            if employee_id:
                rows = conn.execute(
                    "SELECT decl_id, declaration_json FROM declarations WHERE employee_id = ? ORDER BY submitted_date ASC, coverage_start_date ASC",
                    (employee_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT decl_id, declaration_json FROM declarations ORDER BY submitted_date ASC, coverage_start_date ASC"
                ).fetchall()
        return [
            VehicleDeclaration.model_validate_json(self._unseal_text(r["declaration_json"], aad=f"decl:{r['decl_id']}"))
            for r in rows
        ]

    def list_events(self, employee_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if employee_id:
                rows = conn.execute(
                    "SELECT * FROM employee_events WHERE employee_id = ? ORDER BY effective_date ASC",
                    (employee_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM employee_events ORDER BY effective_date ASC"
                ).fetchall()
        return [
            {
                "event_id": r["event_id"],
                "employee_id": r["employee_id"],
                "effective_date": date.fromisoformat(r["effective_date"]),
                "event_type": r["event_type"],
                "payload": json.loads(r["payload_json"]),
            }
            for r in rows
        ]

    def list_trips(self, tax_year: int | None = None, employee_id: str | None = None) -> list[MileageTrip]:
        with self._connect() as conn:
            sql = "SELECT trip_id, trip_json FROM mileage_trips WHERE 1=1"
            params: list[Any] = []
            if tax_year is not None:
                sql += " AND period_ym LIKE ?"
                params.append(f"{tax_year:04d}-%")
            if employee_id is not None:
                sql += " AND employee_id = ?"
                params.append(employee_id)
            sql += " ORDER BY trip_date ASC"
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [
            MileageTrip.model_validate_json(self._unseal_text(r["trip_json"], aad=f"trip:{r['trip_id']}"))
            for r in rows
        ]

    def list_period_closes(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM period_closes ORDER BY period_ym ASC").fetchall()
        return [dict(r) for r in rows]

    def get_shortfall_claim(self, claim_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM shortfall_claims WHERE claim_id = ?", (claim_id,)).fetchone()
        return dict(row) if row is not None else None

    def list_shortfall_claims(self, employee_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if employee_id:
                rows = conn.execute(
                    "SELECT * FROM shortfall_claims WHERE employee_id = ? ORDER BY period_ym ASC, claim_id ASC",
                    (employee_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM shortfall_claims ORDER BY period_ym ASC, claim_id ASC"
                ).fetchall()
        return [dict(r) for r in rows]

    def update_shortfall_claim_status(
        self, claim_id: str, status: str, approved_true_up: Decimal | None = None
    ) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM shortfall_claims WHERE claim_id = ?", (claim_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown shortfall claim: {claim_id}")
            new_amt = str(q_cent(approved_true_up)) if approved_true_up is not None else row["approved_true_up"]
            conn.execute(
                "UPDATE shortfall_claims SET status = ?, approved_true_up = ? WHERE claim_id = ?",
                (status, new_amt, claim_id),
            )
            updated = conn.execute("SELECT * FROM shortfall_claims WHERE claim_id = ?", (claim_id,)).fetchone()
        return dict(updated)

    def store_document(
        self,
        doc_id: str,
        employee_id: str,
        doc_type: str,
        raw_bytes: bytes,
        created_at: str | None = None,
    ) -> str:
        """Persist a supporting PDF/document, encrypting raw bytes at rest when PiiVault is active."""
        digest = hashlib.sha256(raw_bytes).hexdigest()
        ts = created_at or date.today().isoformat()
        if self.pii_vault is not None:
            stored_blob = self.pii_vault.encrypt_blob(raw_bytes, aad=f"doc:{doc_id}")
            enc_flag = 1
        else:
            stored_blob = raw_bytes
            enc_flag = 0
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO encrypted_documents
                (doc_id, employee_id, doc_type, sha256, created_at, content_blob, encrypted)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (doc_id) DO UPDATE SET
                    employee_id = EXCLUDED.employee_id,
                    doc_type = EXCLUDED.doc_type,
                    sha256 = EXCLUDED.sha256,
                    created_at = EXCLUDED.created_at,
                    content_blob = EXCLUDED.content_blob,
                    encrypted = EXCLUDED.encrypted
                """,
                (doc_id, employee_id, doc_type, digest, ts, stored_blob, enc_flag),
            )
        return digest

    def get_document(self, doc_id: str) -> dict[str, Any]:
        """Retrieve and decrypt a stored document."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM encrypted_documents WHERE doc_id = ?",
                (doc_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"Unknown document: {doc_id}")
        raw_blob = bytes(row["content_blob"])
        if int(row["encrypted"]) == 1 or PiiVault.is_encrypted(raw_blob):
            if self.pii_vault is None:
                raise PiiDecryptionError(f"Document {doc_id} is encrypted but no PiiVault key is configured")
            content_bytes = self.pii_vault.decrypt_blob(raw_blob, aad=f"doc:{doc_id}")
        else:
            content_bytes = raw_blob
        return {
            "doc_id": row["doc_id"],
            "employee_id": row["employee_id"],
            "doc_type": row["doc_type"],
            "sha256": row["sha256"],
            "created_at": row["created_at"],
            "encrypted": bool(int(row["encrypted"])),
            "content_bytes": content_bytes,
        }

    def rotate_pii_key(self, new_vault: PiiVault) -> dict[str, int]:
        """Re-encrypt all PII JSON rows and encrypted documents in place under new_vault."""
        decryptor = self.pii_vault or new_vault
        counts = {"employees": 0, "declarations": 0, "mileage_trips": 0, "documents": 0}
        with self._connect() as conn:
            emp_rows = conn.execute("SELECT employee_id, employee_json FROM employees").fetchall()
            for r in emp_rows:
                raw = r["employee_json"]
                aad = f"employee:{r['employee_id']}"
                plain = decryptor.decrypt_text(raw, aad=aad) if PiiVault.is_encrypted(raw) else raw
                conn.execute(
                    "UPDATE employees SET employee_json = ? WHERE employee_id = ?",
                    (new_vault.encrypt_text(plain, aad=aad), r["employee_id"]),
                )
                counts["employees"] += 1

            decl_rows = conn.execute("SELECT decl_id, declaration_json FROM declarations").fetchall()
            for r in decl_rows:
                raw = r["declaration_json"]
                aad = f"decl:{r['decl_id']}"
                plain = decryptor.decrypt_text(raw, aad=aad) if PiiVault.is_encrypted(raw) else raw
                conn.execute(
                    "UPDATE declarations SET declaration_json = ? WHERE decl_id = ?",
                    (new_vault.encrypt_text(plain, aad=aad), r["decl_id"]),
                )
                counts["declarations"] += 1

            trip_rows = conn.execute("SELECT trip_id, trip_json FROM mileage_trips").fetchall()
            for r in trip_rows:
                raw = r["trip_json"]
                aad = f"trip:{r['trip_id']}"
                plain = decryptor.decrypt_text(raw, aad=aad) if PiiVault.is_encrypted(raw) else raw
                conn.execute(
                    "UPDATE mileage_trips SET trip_json = ? WHERE trip_id = ?",
                    (new_vault.encrypt_text(plain, aad=aad), r["trip_id"]),
                )
                counts["mileage_trips"] += 1

            doc_rows = conn.execute("SELECT doc_id, content_blob, encrypted FROM encrypted_documents").fetchall()
            for r in doc_rows:
                blob = bytes(r["content_blob"])
                aad = f"doc:{r['doc_id']}"
                plain_blob = (
                    decryptor.decrypt_blob(blob, aad=aad)
                    if (int(r["encrypted"]) == 1 or PiiVault.is_encrypted(blob))
                    else blob
                )
                conn.execute(
                    "UPDATE encrypted_documents SET content_blob = ?, encrypted = 1 WHERE doc_id = ?",
                    (new_vault.encrypt_blob(plain_blob, aad=aad), r["doc_id"]),
                )
                counts["documents"] += 1

        self.pii_vault = new_vault
        return counts

    def record_declaration_review(
        self,
        decl_id: str,
        employee_id: str,
        status: str,
        confidence: float,
        issues: list[str],
        reviewer_note: str = "",
    ) -> None:
        """Persist or update a human-review queue entry for a parsed insurance dec page."""
        now_iso = date.today().isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO declaration_reviews
                (decl_id, employee_id, status, confidence, issues_json, reviewer_note, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (decl_id) DO UPDATE SET
                    employee_id = EXCLUDED.employee_id,
                    status = EXCLUDED.status,
                    confidence = EXCLUDED.confidence,
                    issues_json = EXCLUDED.issues_json,
                    reviewer_note = EXCLUDED.reviewer_note,
                    updated_at = EXCLUDED.updated_at
                """,
                (decl_id, employee_id, status, float(confidence), json.dumps(issues), reviewer_note, now_iso),
            )

    def list_declaration_reviews(self, status: str | None = None) -> list[dict[str, Any]]:
        """List human-review queue declarations optionally filtered by status."""
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM declaration_reviews WHERE status = ? ORDER BY updated_at DESC, decl_id ASC",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM declaration_reviews ORDER BY updated_at DESC, decl_id ASC"
                ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["issues"] = json.loads(d.pop("issues_json"))
            out.append(d)
        return out

    def update_declaration_review(
        self, decl_id: str, approved: bool, reviewer_note: str = ""
    ) -> dict[str, Any]:
        """Approve or reject a queued §6.06 declaration and synchronize verification state."""
        new_status = "approved" if approved else "rejected"
        now_iso = date.today().isoformat()
        with self._connect() as conn:
            drow = conn.execute(
                "SELECT decl_id, declaration_json FROM declarations WHERE decl_id = ?",
                (decl_id,),
            ).fetchone()
            if drow is None:
                raise KeyError(f"Unknown declaration: {decl_id}")
            decl = VehicleDeclaration.model_validate_json(
                self._unseal_text(drow["declaration_json"], aad=f"decl:{decl_id}")
            )
            decl.insurance_limits_verified = bool(approved)
            sealed = self._seal_text(decl.model_dump_json(), aad=f"decl:{decl_id}")
            conn.execute(
                "UPDATE declarations SET declaration_json = ? WHERE decl_id = ?",
                (sealed, decl_id),
            )
            conn.execute(
                """
                INSERT INTO declaration_reviews
                (decl_id, employee_id, status, confidence, issues_json, reviewer_note, updated_at)
                VALUES (
                    ?, ?, ?,
                    COALESCE((SELECT confidence FROM declaration_reviews WHERE decl_id = ?), 1.0),
                    COALESCE((SELECT issues_json FROM declaration_reviews WHERE decl_id = ?), '[]'),
                    ?, ?
                )
                ON CONFLICT (decl_id) DO UPDATE SET
                    employee_id = EXCLUDED.employee_id,
                    status = EXCLUDED.status,
                    confidence = EXCLUDED.confidence,
                    issues_json = EXCLUDED.issues_json,
                    reviewer_note = EXCLUDED.reviewer_note,
                    updated_at = EXCLUDED.updated_at
                """,
                (decl_id, decl.employee_id, new_status, decl_id, decl_id, reviewer_note, now_iso),
            )
            rrow = conn.execute("SELECT * FROM declaration_reviews WHERE decl_id = ?", (decl_id,)).fetchone()
        res = dict(rrow)
        res["issues"] = json.loads(res.pop("issues_json"))
        return res

    def register_export_artifact(
        self,
        artifact_id: str,
        period_ym: str,
        artifact_type: str,
        filename: str,
        file_path: Path | str,
        media_type: str,
        employee_id: str | None = None,
    ) -> dict[str, Any]:
        """Register a generated payroll CSV or PDF artifact with SHA-256 checksum."""
        period_ym = canonical_period_ym(period_ym)
        p = Path(file_path).resolve()
        digest = hashlib.sha256(p.read_bytes()).hexdigest()
        now_iso = date.today().isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO export_artifacts
                (artifact_id, period_ym, artifact_type, employee_id, filename, file_path, media_type, sha256, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (artifact_id) DO UPDATE SET
                    period_ym = EXCLUDED.period_ym,
                    artifact_type = EXCLUDED.artifact_type,
                    employee_id = EXCLUDED.employee_id,
                    filename = EXCLUDED.filename,
                    file_path = EXCLUDED.file_path,
                    media_type = EXCLUDED.media_type,
                    sha256 = EXCLUDED.sha256,
                    created_at = EXCLUDED.created_at
                """,
                (artifact_id, period_ym, artifact_type, employee_id, filename, str(p), media_type, digest, now_iso),
            )
        return {
            "artifact_id": artifact_id,
            "period_ym": period_ym,
            "artifact_type": artifact_type,
            "employee_id": employee_id,
            "filename": filename,
            "file_path": str(p),
            "media_type": media_type,
            "sha256": digest,
            "created_at": now_iso,
        }

    def list_export_artifacts(self, employee_id: str | None = None) -> list[dict[str, Any]]:
        """List registered downloadable export artifacts, optionally scoped to an employee_id."""
        with self._connect() as conn:
            if employee_id is not None:
                rows = conn.execute(
                    "SELECT * FROM export_artifacts WHERE employee_id = ? ORDER BY period_ym DESC, artifact_id ASC",
                    (employee_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM export_artifacts ORDER BY period_ym DESC, artifact_id ASC"
                ).fetchall()
        return [dict(r) for r in rows]

    def get_export_artifact(self, artifact_id: str) -> dict[str, Any]:
        """Fetch one export artifact metadata row by ID."""
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM export_artifacts WHERE artifact_id = ?", (artifact_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown export artifact: {artifact_id}")
        return dict(row)

    def record_prior_period_adjustment(
        self,
        adj_id: str,
        target_open_period_ym: str,
        original_closed_period_ym: str,
        employee_id: str,
        adjustment_type: str,
        tax_free_delta: Decimal = Decimal("0.00"),
        taxable_delta: Decimal = Decimal("0.00"),
        true_up_delta: Decimal = Decimal("0.00"),
        reason: str = "",
    ) -> dict[str, Any]:
        """Post an append-only prior-period delta into a future open period without mutating sealed history."""
        target_open_period_ym = canonical_period_ym(target_open_period_ym)
        original_closed_period_ym = canonical_period_ym(original_closed_period_ym)
        now_iso = date.today().isoformat()
        with self._connect() as conn:
            orig_row = conn.execute(
                "SELECT period_ym FROM period_closes WHERE period_ym = ?",
                (original_closed_period_ym,),
            ).fetchone()
            if orig_row is None:
                raise ValueError(f"Original period {original_closed_period_ym} is not closed yet")
            target_row = conn.execute(
                "SELECT period_ym FROM period_closes WHERE period_ym = ?",
                (target_open_period_ym,),
            ).fetchone()
            if target_row is not None:
                raise PeriodAlreadyClosedError(
                    f"Target period {target_open_period_ym} is already closed; adjustments must target an open period."
                )
            conn.execute(
                """
                INSERT INTO period_adjustments (
                    adj_id, target_open_period_ym, original_closed_period_ym, employee_id,
                    adjustment_type, tax_free_delta, taxable_delta, true_up_delta, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (adj_id) DO UPDATE SET
                    target_open_period_ym = EXCLUDED.target_open_period_ym,
                    original_closed_period_ym = EXCLUDED.original_closed_period_ym,
                    employee_id = EXCLUDED.employee_id,
                    adjustment_type = EXCLUDED.adjustment_type,
                    tax_free_delta = EXCLUDED.tax_free_delta,
                    taxable_delta = EXCLUDED.taxable_delta,
                    true_up_delta = EXCLUDED.true_up_delta,
                    reason = EXCLUDED.reason,
                    created_at = EXCLUDED.created_at
                """,
                (
                    adj_id,
                    target_open_period_ym,
                    original_closed_period_ym,
                    employee_id,
                    adjustment_type,
                    str(q_cent(tax_free_delta)),
                    str(q_cent(taxable_delta)),
                    str(q_cent(true_up_delta)),
                    reason,
                    now_iso,
                ),
            )
            row = conn.execute("SELECT * FROM period_adjustments WHERE adj_id = ?", (adj_id,)).fetchone()
        return dict(row)

    def list_document_metadata(self, employee_id: str | None = None) -> list[dict[str, Any]]:
        """List stored document metadata without exposing raw encrypted/PDF blobs."""
        with self._connect() as conn:
            if employee_id is not None:
                rows = conn.execute(
                    "SELECT doc_id, employee_id, doc_type, sha256, created_at, encrypted FROM encrypted_documents WHERE employee_id = ? ORDER BY created_at DESC, doc_id ASC",
                    (employee_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT doc_id, employee_id, doc_type, sha256, created_at, encrypted FROM encrypted_documents ORDER BY created_at DESC, doc_id ASC"
                ).fetchall()
        return [
            {
                "doc_id": r["doc_id"],
                "employee_id": r["employee_id"],
                "doc_type": r["doc_type"],
                "sha256": r["sha256"],
                "created_at": r["created_at"],
                "encrypted": bool(int(r["encrypted"])),
            }
            for r in rows
        ]

    def list_employee_period_items(self, employee_id: str) -> list[dict[str, Any]]:
        """Return closed monthly payroll line items for a single employee."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM period_line_items WHERE employee_id = ? ORDER BY period_ym DESC",
                (employee_id,),
            ).fetchall()
        return self._hydrate_employee_names([dict(r) for r in rows])

    def list_period_line_items(self, period_ym: str) -> list[dict[str, Any]]:
        """Return all closed monthly payroll line items for `period_ym`."""
        period_ym = canonical_period_ym(period_ym)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM period_line_items WHERE period_ym = ? ORDER BY employee_id ASC",
                (period_ym,),
            ).fetchall()
        return self._hydrate_employee_names([dict(r) for r in rows])

    def record_autonomous_close_run(
        self,
        *,
        run_id: str,
        period_ym: str,
        stage: str,
        as_of_date: date,
        status: str,
        auto_approved: bool,
        exceptions: list[dict[str, Any]],
        nudges: list[dict[str, Any]],
        drift: dict[str, Any],
        true_up_total: Decimal,
        reserve_cap: Decimal,
        seal_sha256: str = "",
    ) -> dict[str, Any]:
        """Persist a Rung-2 autonomous T-5d pre-close or exception-only close gate record."""
        period_ym = canonical_period_ym(period_ym)
        created_at = datetime.now(timezone.utc).isoformat()
        with self._connect(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO autonomous_close_runs (
                    run_id, period_ym, stage, as_of_date, status, auto_approved,
                    exceptions_json, nudges_json, drift_json, true_up_total, reserve_cap,
                    seal_sha256, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (run_id) DO UPDATE SET
                    status = EXCLUDED.status,
                    auto_approved = EXCLUDED.auto_approved,
                    exceptions_json = EXCLUDED.exceptions_json,
                    nudges_json = EXCLUDED.nudges_json,
                    drift_json = EXCLUDED.drift_json,
                    true_up_total = EXCLUDED.true_up_total,
                    reserve_cap = EXCLUDED.reserve_cap,
                    seal_sha256 = EXCLUDED.seal_sha256,
                    created_at = EXCLUDED.created_at
                """,
                (
                    run_id,
                    period_ym,
                    stage,
                    as_of_date.isoformat(),
                    status,
                    1 if auto_approved else 0,
                    json.dumps(exceptions, sort_keys=True),
                    json.dumps(nudges, sort_keys=True),
                    json.dumps(drift, sort_keys=True),
                    str(q_cent(true_up_total)),
                    str(q_cent(reserve_cap)),
                    seal_sha256,
                    created_at,
                ),
            )
            row = conn.execute("SELECT * FROM autonomous_close_runs WHERE run_id = ?", (run_id,)).fetchone()
        return self._decode_autonomous_run(dict(row))

    @staticmethod
    def _decode_autonomous_run(raw: dict[str, Any]) -> dict[str, Any]:
        return {
            "run_id": raw["run_id"],
            "period_ym": raw["period_ym"],
            "stage": raw["stage"],
            "as_of_date": raw["as_of_date"],
            "status": raw["status"],
            "auto_approved": bool(int(raw["auto_approved"])),
            "exceptions": json.loads(raw["exceptions_json"]),
            "nudges": json.loads(raw["nudges_json"]),
            "drift": json.loads(raw["drift_json"]),
            "true_up_total": raw["true_up_total"],
            "reserve_cap": raw["reserve_cap"],
            "seal_sha256": raw["seal_sha256"],
            "created_at": raw["created_at"],
        }

    def list_autonomous_close_runs(self, period_ym: str | None = None) -> list[dict[str, Any]]:
        """List autonomous pre-close and close gate records (most recent first)."""
        with self._connect() as conn:
            if period_ym is not None:
                cym = canonical_period_ym(period_ym)
                rows = conn.execute(
                    "SELECT * FROM autonomous_close_runs WHERE period_ym = ? ORDER BY created_at DESC, run_id DESC",
                    (cym,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM autonomous_close_runs ORDER BY created_at DESC, run_id DESC"
                ).fetchall()
        return [self._decode_autonomous_run(dict(r)) for r in rows]

    def record_paycheck_reconciliation(
        self,
        *,
        recon_id: str,
        period_ym: str,
        provider: str,
        batch_ref: str,
        status: str,
        expected_total: Decimal,
        actual_total: Decimal,
        net_delta: Decimal,
        employee_deltas: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Persist post-paycheck net-delta tie-out against a sealed monthly close."""
        period_ym = canonical_period_ym(period_ym)
        created_at = datetime.now(timezone.utc).isoformat()
        with self._connect(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO paycheck_reconciliations (
                    recon_id, period_ym, provider, batch_ref, status,
                    expected_total, actual_total, net_delta, employee_deltas_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (recon_id) DO UPDATE SET
                    status = EXCLUDED.status,
                    expected_total = EXCLUDED.expected_total,
                    actual_total = EXCLUDED.actual_total,
                    net_delta = EXCLUDED.net_delta,
                    employee_deltas_json = EXCLUDED.employee_deltas_json,
                    created_at = EXCLUDED.created_at
                """,
                (
                    recon_id,
                    period_ym,
                    provider,
                    batch_ref,
                    status,
                    str(q_cent(expected_total)),
                    str(q_cent(actual_total)),
                    str(q_cent(net_delta)),
                    json.dumps(employee_deltas, sort_keys=True),
                    created_at,
                ),
            )
            row = conn.execute("SELECT * FROM paycheck_reconciliations WHERE recon_id = ?", (recon_id,)).fetchone()
        raw = dict(row)
        return {
            "recon_id": raw["recon_id"],
            "period_ym": raw["period_ym"],
            "provider": raw["provider"],
            "batch_ref": raw["batch_ref"],
            "status": raw["status"],
            "expected_total": raw["expected_total"],
            "actual_total": raw["actual_total"],
            "net_delta": raw["net_delta"],
            "employee_deltas": json.loads(raw["employee_deltas_json"]),
            "created_at": raw["created_at"],
        }

    def list_paycheck_reconciliations(self, period_ym: str | None = None) -> list[dict[str, Any]]:
        """List post-paycheck reconciliation batches."""
        with self._connect() as conn:
            if period_ym is not None:
                cym = canonical_period_ym(period_ym)
                rows = conn.execute(
                    "SELECT * FROM paycheck_reconciliations WHERE period_ym = ? ORDER BY created_at DESC, recon_id DESC",
                    (cym,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM paycheck_reconciliations ORDER BY created_at DESC, recon_id DESC"
                ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            raw = dict(r)
            out.append(
                {
                    "recon_id": raw["recon_id"],
                    "period_ym": raw["period_ym"],
                    "provider": raw["provider"],
                    "batch_ref": raw["batch_ref"],
                    "status": raw["status"],
                    "expected_total": raw["expected_total"],
                    "actual_total": raw["actual_total"],
                    "net_delta": raw["net_delta"],
                    "employee_deltas": json.loads(raw["employee_deltas_json"]),
                    "created_at": raw["created_at"],
                }
            )
        return out

    def list_all_period_line_items(self, tax_year: int | None = None) -> list[dict[str, Any]]:
        """Return all closed monthly payroll line items, optionally filtered by `tax_year`."""
        with self._connect() as conn:
            if tax_year is not None:
                rows = conn.execute(
                    """
                    SELECT li.*
                    FROM period_line_items li
                    JOIN period_closes pc ON pc.period_ym = li.period_ym
                    WHERE pc.tax_year = ?
                    ORDER BY li.period_ym ASC, li.employee_id ASC
                    """,
                    (tax_year,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM period_line_items ORDER BY period_ym ASC, employee_id ASC"
                ).fetchall()
        return self._hydrate_employee_names([dict(r) for r in rows])

    def record_merkle_anchor(
        self,
        *,
        anchor_id: str,
        tax_year: int,
        merkle_root_sha256: str,
        leaf_count: int,
        tsa_provider: str,
        serial_number: str,
        gen_time_utc: str,
        bundle_dir: str,
        anchor_payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Persist a Rung-3 RFC 3161 Merkle tree anchor record."""
        created_at = datetime.now(timezone.utc).isoformat()
        with self._connect(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO merkle_anchors (
                    anchor_id, tax_year, merkle_root_sha256, leaf_count, tsa_provider,
                    serial_number, gen_time_utc, bundle_dir, anchor_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (anchor_id) DO UPDATE SET
                    merkle_root_sha256 = EXCLUDED.merkle_root_sha256,
                    leaf_count = EXCLUDED.leaf_count,
                    tsa_provider = EXCLUDED.tsa_provider,
                    serial_number = EXCLUDED.serial_number,
                    gen_time_utc = EXCLUDED.gen_time_utc,
                    bundle_dir = EXCLUDED.bundle_dir,
                    anchor_json = EXCLUDED.anchor_json,
                    created_at = EXCLUDED.created_at
                """,
                (
                    anchor_id,
                    tax_year,
                    merkle_root_sha256,
                    leaf_count,
                    tsa_provider,
                    serial_number,
                    gen_time_utc,
                    bundle_dir,
                    json.dumps(anchor_payload, sort_keys=True),
                    created_at,
                ),
            )
            row = conn.execute("SELECT * FROM merkle_anchors WHERE anchor_id = ?", (anchor_id,)).fetchone()
        raw = dict(row)
        return {
            "anchor_id": raw["anchor_id"],
            "tax_year": int(raw["tax_year"]),
            "merkle_root_sha256": raw["merkle_root_sha256"],
            "leaf_count": int(raw["leaf_count"]),
            "tsa_provider": raw["tsa_provider"],
            "serial_number": raw["serial_number"],
            "gen_time_utc": raw["gen_time_utc"],
            "bundle_dir": raw["bundle_dir"],
            "anchor_payload": json.loads(raw["anchor_json"]),
            "created_at": raw["created_at"],
        }

    def list_merkle_anchors(self, tax_year: int | None = None) -> list[dict[str, Any]]:
        """List RFC 3161 Merkle anchor records (most recent first)."""
        with self._connect() as conn:
            if tax_year is not None:
                rows = conn.execute(
                    "SELECT * FROM merkle_anchors WHERE tax_year = ? ORDER BY created_at DESC, anchor_id DESC",
                    (tax_year,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM merkle_anchors ORDER BY created_at DESC, anchor_id DESC"
                ).fetchall()
        return [
            {
                "anchor_id": r["anchor_id"],
                "tax_year": int(r["tax_year"]),
                "merkle_root_sha256": r["merkle_root_sha256"],
                "leaf_count": int(r["leaf_count"]),
                "tsa_provider": r["tsa_provider"],
                "serial_number": r["serial_number"],
                "gen_time_utc": r["gen_time_utc"],
                "bundle_dir": r["bundle_dir"],
                "anchor_payload": json.loads(r["anchor_json"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

"""Append-only SQLite monthly/quarterly FAVR payroll close ledger."""

from __future__ import annotations

import calendar
import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator

from .calculator import calculate_driver_rate, compute_coverage_proration, resolve_standard_auto
from .compliance import EMPLOYER_FICA_RATE
from .crypto import PiiDecryptionError, PiiVault
from .data_loader import SnapshotStore
from .db import open_sqlite_connection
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


class FavrLedger:
    """Append-only SQLite ledger for monthly FAVR payroll closes, Form 941, and W-2 Box 12L."""

    def __init__(self, db_path: Path | str, pii_vault: PiiVault | None = None) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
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
    def _connect(self, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        conn = open_sqlite_connection(
            self.db_path,
            isolation_level=None if immediate else "",
        )
        try:
            if immediate:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if immediate:
                conn.execute("COMMIT")
            else:
                conn.commit()
        except Exception:
            try:
                if immediate:
                    conn.execute("ROLLBACK")
                else:
                    conn.rollback()
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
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
                    seal_sha256 TEXT NOT NULL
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
                """
            )

    def upsert_program(self, program_id: str, program: FavrProgramConfig) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO programs (program_id, config_json) VALUES (?, ?)",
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
                "INSERT OR REPLACE INTO employees (employee_id, employee_json) VALUES (?, ?)",
                (employee.employee_id, sealed),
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
                INSERT OR REPLACE INTO employee_events
                (event_id, employee_id, effective_date, event_type, payload_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (event_id, employee_id, effective_date.isoformat(), event_type, json.dumps(payload)),
            )

    def record_declaration(self, decl_id: str, decl: VehicleDeclaration) -> None:
        sealed = self._seal_text(decl.model_dump_json(), aad=f"decl:{decl_id}")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO declarations
                (decl_id, employee_id, declaration_type, submitted_date, coverage_start_date, policy_expiration_date, declaration_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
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
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO mileage_trips (trip_id, employee_id, trip_date, period_ym, trip_json)
                VALUES (?, ?, ?, ?, ?)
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
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO shortfall_claims
                (claim_id, employee_id, period_ym, state, documented_actual_cost, approved_true_up, receipt_ref, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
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
    ) -> dict[str, Any]:
        """Close and cryptographically seal one monthly FAVR payroll period."""
        return self.close_month_multi_profile(
            [program_id],
            period_ym=period_ym,
            store=store,
            auto_heal_strict_state_floor=auto_heal_strict_state_floor,
        )

    def close_month_multi_profile(
        self,
        program_ids: list[str],
        period_ym: str,
        store: SnapshotStore,
        auto_heal_strict_state_floor: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Close one or more FAVR vehicle profiles for a month, consolidating payroll/GL/941."""
        if not program_ids:
            raise ValueError("program_ids must contain at least one program_id")
        year_str, month_str = period_ym.split("-")
        year, month = int(year_str), int(month_str)
        days_in_month = calendar.monthrange(year, month)[1]
        month_start = date(year, month, 1)
        month_end = date(year, month, days_in_month)
        quarter = ((month - 1) // 3) + 1
        rules = store.irs_params["statutory_rules"]
        deadline_days = int(rules["declaration_deadline_days"])

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT period_ym FROM period_closes WHERE period_ym = ?", (period_ym,)
            ).fetchone()
            if existing is not None:
                raise PeriodAlreadyClosedError(f"Period {period_ym} is already closed and sealed.")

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
            all_decls = [
                VehicleDeclaration.model_validate_json(self._unseal_text(r["declaration_json"], aad=f"decl:{r['decl_id']}"))
                for r in decl_rows
            ]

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

        decls_by_emp: dict[str, list[VehicleDeclaration]] = {}
        for d in all_decls:
            decls_by_emp.setdefault(d.employee_id, []).append(d)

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

        use_profile_filter = len(program_ids) > 1 or any(e.program_id != "MAIN" for e in all_employees)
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

        for pid in program_ids:
            program = self.get_program(pid)
            std_auto = resolve_standard_auto(program, store)
            std_cost = q_cent(std_auto.msrp)
            min_emp_cost = q_cent(std_cost * Decimal(str(rules["min_employee_vehicle_cost_pct"])))
            employees = [e for e in all_employees if e.program_id == pid] if use_profile_filter else list(all_employees)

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
                reasons: list[str] = []
                emp_decls = decls_by_emp.get(eid, [])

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

                    if latest_decl.purchase_or_cap_cost < min_emp_cost:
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

            qualifying = [r for r in candidate_rows if not r["reasons"]]
            mgmt_qual = sum(1 for r in qualifying if r["employee"].is_management)
            prof_ok = (
                len(qualifying) >= int(rules["min_employees"])
                and (mgmt_qual * 2 <= len(qualifying))
                and std_cost <= store.get_max_standard_auto_cost(year)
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
                    reasons.append("IRS-6.01-PLAN-DISQUALIFIED")

                emp_ok = prof_ok and (len(reasons) == 0)
                base_favr = q_cent(row["fixed_paid"] + row["variable_paid"])
                true_up = row["true_up"]
                high_pay = row["high_mileage_paid"]
                irs_cap = row["irs_cap"]
                prior_info = row["prior_info"]

                if emp_ok:
                    tax_free = q_cent(base_favr + true_up)
                    taxable_excess = Decimal("0.00")
                elif month == 12 and row["annual_cliff_failed"]:
                    ytd_base = q_cent(prior_info["base_favr"] + base_favr)
                    ytd_cap = q_cent(prior_info["irs_cap"] + irs_cap)
                    target_ytd_excess = q_cent(max(Decimal("0.00"), ytd_base - ytd_cap))
                    taxable_excess = q_cent(target_ytd_excess - prior_info["taxable_excess"])
                    tax_free = q_cent(base_favr + true_up - taxable_excess)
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

        # Also apply any prior-period adjustments for terminated/inactive employees not active this month
        emp_lookup = {e.employee_id: e for e in all_employees}
        for eid, emp_adj in sorted(adj_by_emp.items()):
            if eid in emp_ids_seen or eid not in emp_lookup:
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

        if not dry_run:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO period_closes (
                        period_ym, tax_year, quarter, snapshot_id, snapshot_sha256,
                        plan_compliant, qualifying_count, total_tax_free, total_taxable_wages,
                        total_true_up, total_employer_fica, seal_sha256
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    ),
                )
                conn.executemany(
                    """
                    INSERT INTO period_line_items (
                        period_ym, employee_id, employee_name, state, active_days, days_in_month,
                        substantiated_miles, fixed_paid, variable_paid, high_mileage_paid,
                        ca_2802_true_up, irs_standard_cap, tax_free_reimbursement,
                        taxable_high_mileage_wages, taxable_noncompliant_excess,
                        employer_fica_tax, depreciation_in_fixed, compliant, reasons_json
                    ) VALUES (
                        :period_ym, :employee_id, :employee_name, :state, :active_days, :days_in_month,
                        :substantiated_miles, :fixed_paid, :variable_paid, :high_mileage_paid,
                        :ca_2802_true_up, :irs_standard_cap, :tax_free_reimbursement,
                        :taxable_high_mileage_wages, :taxable_noncompliant_excess,
                        :employer_fica_tax, :depreciation_in_fixed, :compliant, :reasons_json
                    )
                    """,
                    line_items,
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

        grouped: dict[str, list[sqlite3.Row]] = {}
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
                    "w2_box_12_code_l_nontaxable": str(tax_free),
                    "w2_box_1_3_5_taxable": str(taxable_total),
                    "taxable_high_mileage_wages": str(taxable_high),
                    "taxable_noncompliant_excess": str(taxable_excess),
                    "employer_fica_tax": str(fica),
                    "annual_depreciation_in_fixed": str(dep),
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
                INSERT OR REPLACE INTO encrypted_documents
                (doc_id, employee_id, doc_type, sha256, created_at, content_blob, encrypted)
                VALUES (?, ?, ?, ?, ?, ?, ?)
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
                INSERT OR REPLACE INTO declaration_reviews
                (decl_id, employee_id, status, confidence, issues_json, reviewer_note, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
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
                INSERT OR REPLACE INTO declaration_reviews
                (decl_id, employee_id, status, confidence, issues_json, reviewer_note, updated_at)
                VALUES (
                    ?, ?, ?,
                    COALESCE((SELECT confidence FROM declaration_reviews WHERE decl_id = ?), 1.0),
                    COALESCE((SELECT issues_json FROM declaration_reviews WHERE decl_id = ?), '[]'),
                    ?, ?
                )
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
        p = Path(file_path).resolve()
        digest = hashlib.sha256(p.read_bytes()).hexdigest()
        now_iso = date.today().isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO export_artifacts
                (artifact_id, period_ym, artifact_type, employee_id, filename, file_path, media_type, sha256, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                INSERT OR REPLACE INTO period_adjustments (
                    adj_id, target_open_period_ym, original_closed_period_ym, employee_id,
                    adjustment_type, tax_free_delta, taxable_delta, true_up_delta, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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

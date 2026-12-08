"""Role-based access control, magic-link sessions, scrypt passwords, and hash-chained audit log."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Literal

from pydantic import BaseModel

from .db import UnifiedConnection, is_postgres_dsn, open_db_connection


Role = Literal["admin", "payroll", "driver", "auditor"]
VALID_ROLES: set[str] = {"admin", "payroll", "driver", "auditor"}
VALID_ACTION_TYPES: set[str] = {
    "section_606_upload",
    "mileage_upload",
    "shortfall_claim",
    "email_in_mileage",
    "email_in_dec_page",
}


class AuthError(PermissionError):
    """Authentication (401) or authorization (403) error."""

    def __init__(self, message: str, status_code: int = 403) -> None:
        super().__init__(message)
        self.status_code = status_code


class AuthPrincipal(BaseModel):
    """Authenticated user context resolved from a bearer session token."""

    user_id: str
    email: str
    role: Role
    employee_id: str | None = None


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _hash_password(password: str, salt: bytes | None = None) -> str:
    salt_bytes = salt if salt is not None else os.urandom(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt_bytes, n=16384, r=8, p=1)
    return f"{salt_bytes.hex()}:{dk.hex()}"


def _verify_password(password: str, stored_hash: str) -> bool:
    if ":" not in stored_hash:
        return False
    salt_hex, dk_hex = stored_hash.split(":", 1)
    expected = hashlib.scrypt(
        password.encode("utf-8"),
        salt=bytes.fromhex(salt_hex),
        n=16384,
        r=8,
        p=1,
    )
    return hmac.compare_digest(expected.hex(), dk_hex)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _compute_entry_hash(
    prev_hash: str,
    timestamp_utc: str,
    actor_user_id: str,
    actor_role: str,
    action: str,
    target_id: str,
    payload_sha256: str,
) -> str:
    raw = f"{prev_hash}|{timestamp_utc}|{actor_user_id}|{actor_role}|{action}|{target_id}|{payload_sha256}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class AuthStore:
    """Dual-engine (SQLite WAL / PostgreSQL) RBAC, single-use auth, and tamper-evident audit chain."""

    def __init__(self, db_path: Path | str) -> None:
        self._is_postgres = is_postgres_dsn(db_path)
        self.db_path: Path | str = str(db_path) if self._is_postgres else Path(db_path)
        if not self._is_postgres:
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self, immediate: bool = False) -> Iterator[UnifiedConnection]:
        with open_db_connection(self.db_path, immediate=immediate) as conn:
            yield conn

    def _init_schema(self) -> None:
        with self._connect(immediate=self._is_postgres) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id TEXT PRIMARY KEY,
                    email TEXT UNIQUE NOT NULL,
                    role TEXT NOT NULL,
                    employee_id TEXT,
                    password_hash TEXT,
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS magic_links (
                    token_hash TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    expires_at_utc TEXT NOT NULL,
                    used INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    session_hash TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    expires_at_utc TEXT NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS driver_action_tokens (
                    token_hash TEXT PRIMARY KEY,
                    employee_id TEXT NOT NULL,
                    program_id TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    expires_at_utc TEXT NOT NULL,
                    single_use INTEGER NOT NULL DEFAULT 1,
                    used INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS audit_events (
                    seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp_utc TEXT NOT NULL,
                    actor_user_id TEXT NOT NULL,
                    actor_role TEXT NOT NULL,
                    action TEXT NOT NULL,
                    target_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS processed_imap_uids (
                    mailbox_key TEXT NOT NULL,
                    uid TEXT NOT NULL,
                    status TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    processed_at_utc TEXT NOT NULL,
                    PRIMARY KEY (mailbox_key, uid)
                );
                """
            )

    def _append_audit_with_conn(
        self,
        conn: UnifiedConnection,
        actor_user_id: str,
        actor_role: str,
        action: str,
        target_id: str,
        payload: dict[str, Any],
    ) -> str:
        ts = _utc_now().isoformat()
        payload_json = json.dumps(payload, sort_keys=True, default=str)
        payload_sha256 = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
        last = conn.execute(
            "SELECT entry_hash FROM audit_events ORDER BY seq_id DESC LIMIT 1"
        ).fetchone()
        prev_hash = last["entry_hash"] if last is not None else "GENESIS"
        entry_hash = _compute_entry_hash(
            prev_hash, ts, actor_user_id, actor_role, action, target_id, payload_sha256
        )
        conn.execute(
            """
            INSERT INTO audit_events (
                timestamp_utc, actor_user_id, actor_role, action, target_id,
                payload_json, payload_sha256, prev_hash, entry_hash
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts,
                actor_user_id,
                actor_role,
                action,
                target_id,
                payload_json,
                payload_sha256,
                prev_hash,
                entry_hash,
            ),
        )
        return entry_hash

    def append_audit_event(
        self,
        actor_user_id: str,
        actor_role: str,
        action: str,
        target_id: str,
        payload: dict[str, Any],
    ) -> str:
        """Append a cryptographically chained event to audit_events."""
        with self._connect(immediate=True) as conn:
            return self._append_audit_with_conn(
                conn, actor_user_id, actor_role, action, target_id, payload
            )

    def verify_audit_chain(self) -> tuple[bool, int]:
        """Verify every audit_events row's payload digest and prev_hash->entry_hash chain."""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM audit_events ORDER BY seq_id ASC").fetchall()

        expected_prev = "GENESIS"
        expected_seq = 1
        for r in rows:
            if r["seq_id"] != expected_seq:
                return False, int(r["seq_id"])
            expected_seq += 1
            if r["prev_hash"] != expected_prev:
                return False, int(r["seq_id"])
            actual_payload_sha = hashlib.sha256(r["payload_json"].encode("utf-8")).hexdigest()
            if actual_payload_sha != r["payload_sha256"]:
                return False, int(r["seq_id"])
            expected_entry = _compute_entry_hash(
                r["prev_hash"],
                r["timestamp_utc"],
                r["actor_user_id"],
                r["actor_role"],
                r["action"],
                r["target_id"],
                r["payload_sha256"],
            )
            if not hmac.compare_digest(r["entry_hash"], expected_entry):
                return False, int(r["seq_id"])
            expected_prev = r["entry_hash"]
        return True, len(rows)

    def create_user(
        self,
        user_id: str,
        email: str,
        role: Role,
        employee_id: str | None = None,
        password: str | None = None,
        actor_user_id: str = "system",
        actor_role: str = "admin",
    ) -> AuthPrincipal:
        """Create or update a portal user with role and optional password."""
        if role not in VALID_ROLES:
            raise ValueError(f"Invalid role: {role}")
        if role == "driver" and not employee_id:
            raise ValueError("Driver role requires employee_id")
        norm_email = email.strip().lower()
        pw_hash = _hash_password(password) if password else None
        now_iso = _utc_now().isoformat()
        with self._connect(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO users (
                    user_id, email, role, employee_id, password_hash, active, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT (user_id) DO UPDATE SET
                    email = EXCLUDED.email,
                    role = EXCLUDED.role,
                    employee_id = EXCLUDED.employee_id,
                    password_hash = EXCLUDED.password_hash,
                    active = EXCLUDED.active,
                    created_at_utc = EXCLUDED.created_at_utc
                """,
                (user_id, norm_email, role, employee_id, pw_hash, now_iso),
            )
            self._append_audit_with_conn(
                conn,
                actor_user_id,
                actor_role,
                "user_created",
                user_id,
                {"email": norm_email, "role": role, "employee_id": employee_id},
            )
        return AuthPrincipal(user_id=user_id, email=norm_email, role=role, employee_id=employee_id)

    def _bootstrap_admin_and_session(
        self,
        conn: UnifiedConnection,
        *,
        user_id: str,
        email: str,
        password: str,
        ttl_hours: int = 12,
        actor_user_id: str = "setup_wizard",
    ) -> tuple[str, AuthPrincipal]:
        """Atomically create the initial admin user and login session inside an open write tx."""
        existing = conn.execute(
            "SELECT COUNT(*) AS c FROM users WHERE role = 'admin' AND active = 1"
        ).fetchone()
        if existing and int(existing["c"]) > 0:
            raise AuthError("OpenFAVR instance is already initialized", status_code=409)

        norm_email = email.strip().lower()
        now = _utc_now()
        pw_hash = _hash_password(password)
        conn.execute(
            """
            INSERT INTO users (
                user_id, email, role, employee_id, password_hash, active, created_at_utc
            ) VALUES (?, ?, 'admin', NULL, ?, 1, ?)
            """,
            (user_id, norm_email, pw_hash, now.isoformat()),
        )
        session_raw = secrets.token_urlsafe(32)
        session_exp = (now + timedelta(hours=ttl_hours)).isoformat()
        conn.execute(
            "INSERT INTO sessions (session_hash, user_id, expires_at_utc, revoked) VALUES (?, ?, ?, 0)",
            (_hash_token(session_raw), user_id, session_exp),
        )
        principal = AuthPrincipal(user_id=user_id, email=norm_email, role="admin", employee_id=None)
        self._append_audit_with_conn(
            conn,
            actor_user_id,
            "admin",
            "user_created",
            user_id,
            {"email": norm_email, "role": "admin", "employee_id": None},
        )
        self._append_audit_with_conn(
            conn,
            principal.user_id,
            principal.role,
            "session_created",
            principal.user_id,
            {"method": "setup_wizard"},
        )
        return session_raw, principal

    def issue_magic_link(self, email: str, ttl_minutes: int = 15) -> str:
        """Issue a single-use magic-link token for an active user."""
        norm_email = email.strip().lower()
        raw_token = secrets.token_urlsafe(32)
        token_hash = _hash_token(raw_token)
        expires = (_utc_now() + timedelta(minutes=ttl_minutes)).isoformat()
        with self._connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT user_id, role FROM users WHERE email = ? AND active = 1",
                (norm_email,),
            ).fetchone()
            if row is None:
                raise AuthError(f"Unknown or inactive user email: {norm_email}", status_code=401)
            conn.execute(
                "INSERT INTO magic_links (token_hash, user_id, expires_at_utc, used) VALUES (?, ?, ?, 0)",
                (token_hash, row["user_id"], expires),
            )
            self._append_audit_with_conn(
                conn,
                row["user_id"],
                row["role"],
                "magic_link_issued",
                row["user_id"],
                {"email": norm_email, "expires_at_utc": expires},
            )
        return raw_token

    def exchange_magic_link(self, raw_token: str, ttl_hours: int = 12) -> tuple[str, AuthPrincipal]:
        """Exchange a single-use magic-link token for a bearer session token."""
        token_hash = _hash_token(raw_token.strip())
        now = _utc_now()
        with self._connect(immediate=True) as conn:
            ml = conn.execute(
                "SELECT token_hash, user_id, expires_at_utc, used FROM magic_links WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            if ml is None or ml["used"] != 0:
                raise AuthError("Invalid or already used magic-link token", status_code=401)
            if datetime.fromisoformat(ml["expires_at_utc"]) < now:
                raise AuthError("Magic-link token expired", status_code=401)

            cur = conn.execute(
                "UPDATE magic_links SET used = 1 WHERE token_hash = ? AND used = 0",
                (token_hash,),
            )
            if cur.rowcount != 1:
                raise AuthError("Magic-link token already redeemed", status_code=401)

            user = conn.execute(
                "SELECT user_id, email, role, employee_id, active FROM users WHERE user_id = ?",
                (ml["user_id"],),
            ).fetchone()
            if user is None or user["active"] != 1:
                raise AuthError("User account inactive", status_code=401)

            session_raw = secrets.token_urlsafe(32)
            session_exp = (now + timedelta(hours=ttl_hours)).isoformat()
            conn.execute(
                "INSERT INTO sessions (session_hash, user_id, expires_at_utc, revoked) VALUES (?, ?, ?, 0)",
                (_hash_token(session_raw), user["user_id"], session_exp),
            )
            principal = AuthPrincipal(
                user_id=user["user_id"],
                email=user["email"],
                role=user["role"],
                employee_id=user["employee_id"],
            )
            self._append_audit_with_conn(
                conn,
                principal.user_id,
                principal.role,
                "session_created",
                principal.user_id,
                {"method": "magic_link"},
            )
        return session_raw, principal

    def authenticate_password(
        self, email: str, password: str, ttl_hours: int = 12
    ) -> tuple[str, AuthPrincipal]:
        """Authenticate an email + password and issue a bearer session token."""
        norm_email = email.strip().lower()
        now = _utc_now()
        with self._connect(immediate=True) as conn:
            user = conn.execute(
                "SELECT user_id, email, role, employee_id, password_hash, active FROM users WHERE email = ?",
                (norm_email,),
            ).fetchone()
            if user is None or user["active"] != 1 or not user["password_hash"]:
                raise AuthError("Invalid credentials", status_code=401)
            if not _verify_password(password, user["password_hash"]):
                raise AuthError("Invalid credentials", status_code=401)

            session_raw = secrets.token_urlsafe(32)
            session_exp = (now + timedelta(hours=ttl_hours)).isoformat()
            conn.execute(
                "INSERT INTO sessions (session_hash, user_id, expires_at_utc, revoked) VALUES (?, ?, ?, 0)",
                (_hash_token(session_raw), user["user_id"], session_exp),
            )
            principal = AuthPrincipal(
                user_id=user["user_id"],
                email=user["email"],
                role=user["role"],
                employee_id=user["employee_id"],
            )
            self._append_audit_with_conn(
                conn,
                principal.user_id,
                principal.role,
                "session_created",
                principal.user_id,
                {"method": "password"},
            )
        return session_raw, principal

    login_with_password = authenticate_password

    def revoke_session(self, raw_token: str | None) -> bool:
        """Revoke an active bearer session token on logout."""
        if not raw_token or not raw_token.strip():
            return False
        cleaned = raw_token.strip()
        if cleaned.lower().startswith("bearer "):
            cleaned = cleaned[7:].strip()
        session_hash = _hash_token(cleaned)
        with self._connect(immediate=True) as conn:
            row = conn.execute(
                """
                SELECT s.user_id, u.role
                FROM sessions s
                JOIN users u ON s.user_id = u.user_id
                WHERE s.session_hash = ? AND s.revoked = 0
                """,
                (session_hash,),
            ).fetchone()
            if row is None:
                return False
            conn.execute("UPDATE sessions SET revoked = 1 WHERE session_hash = ?", (session_hash,))
            self._append_audit_with_conn(
                conn,
                row["user_id"],
                row["role"],
                "session_revoked",
                row["user_id"],
                {},
            )
        return True

    def issue_action_token(
        self,
        employee_id: str,
        action_type: str,
        program_id: str = "MAIN",
        ttl_hours: int = 168,
        single_use: bool = True,
        actor_user_id: str = "system",
        actor_role: str = "admin",
    ) -> str:
        """Issue a scoped driver capability token usable without portal login."""
        if action_type not in VALID_ACTION_TYPES:
            raise ValueError(f"Unsupported action_type '{action_type}'; expected {sorted(VALID_ACTION_TYPES)}")
        raw_token = secrets.token_urlsafe(32)
        token_hash = _hash_token(raw_token)
        expires = (_utc_now() + timedelta(hours=ttl_hours)).isoformat()
        with self._connect(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO driver_action_tokens (
                    token_hash, employee_id, program_id, action_type, expires_at_utc, single_use, used
                ) VALUES (?, ?, ?, ?, ?, ?, 0)
                """,
                (token_hash, employee_id, program_id, action_type, expires, 1 if single_use else 0),
            )
            self._append_audit_with_conn(
                conn,
                actor_user_id,
                actor_role,
                "action_token_issued",
                employee_id,
                {"action_type": action_type, "program_id": program_id, "single_use": single_use},
            )
        return raw_token

    def validate_action_token(
        self,
        raw_token: str,
        expected_action: str | None = None,
        consume: bool = False,
    ) -> dict[str, Any]:
        """Verify a zero-login driver capability token, optionally consuming single-use tokens."""
        cleaned = raw_token.strip()
        if not cleaned:
            raise AuthError("Missing driver action token", status_code=401)
        token_hash = _hash_token(cleaned)
        now = _utc_now()
        with self._connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT * FROM driver_action_tokens WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            if row is None:
                raise AuthError("Invalid driver action token", status_code=401)
            if int(row["single_use"]) == 1 and int(row["used"]) != 0:
                raise AuthError("Driver action token has already been used", status_code=401)
            if datetime.fromisoformat(row["expires_at_utc"]) < now:
                raise AuthError("Driver action token expired", status_code=401)
            if expected_action is not None and row["action_type"] != expected_action:
                raise AuthError(
                    f"Action token is scoped to '{row['action_type']}', not '{expected_action}'",
                    status_code=403,
                )
            if consume and int(row["single_use"]) == 1:
                cur = conn.execute(
                    "UPDATE driver_action_tokens SET used = 1 WHERE token_hash = ? AND used = 0",
                    (token_hash,),
                )
                if cur.rowcount != 1:
                    raise AuthError("Driver action token has already been used", status_code=401)
        return {
            "employee_id": row["employee_id"],
            "program_id": row["program_id"],
            "action_type": row["action_type"],
            "single_use": bool(int(row["single_use"])),
        }

    def consume_action_token(self, raw_token: str) -> bool:
        """Atomically mark a single-use capability token as used after persisted success."""
        cleaned = raw_token.strip()
        if not cleaned:
            return False
        token_hash = _hash_token(cleaned)
        with self._connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT single_use, used FROM driver_action_tokens WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            if row is None:
                return False
            if int(row["single_use"]) == 0:
                return False
            cur = conn.execute(
                "UPDATE driver_action_tokens SET used = 1 WHERE token_hash = ? AND used = 0",
                (token_hash,),
            )
            if cur.rowcount != 1:
                raise AuthError("Driver action token has already been used", status_code=401)
            return True

    def is_imap_uid_processed(self, mailbox_key: str, uid: str) -> bool:
        """Return True if an IMAP mailbox UID has already been committed as ingested."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT status FROM processed_imap_uids WHERE mailbox_key = ? AND uid = ?",
                (mailbox_key, uid),
            ).fetchone()
        return row is not None and row["status"] == "ingested"

    def record_imap_uid(self, mailbox_key: str, uid: str, status: str, detail: str = "") -> None:
        """Record per-UID IMAP ingestion outcome for restart-safe recovery."""
        with self._connect(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO processed_imap_uids (
                    mailbox_key, uid, status, detail, processed_at_utc
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (mailbox_key, uid) DO UPDATE SET
                    status = EXCLUDED.status,
                    detail = EXCLUDED.detail,
                    processed_at_utc = EXCLUDED.processed_at_utc
                """,
                (mailbox_key, uid, status, detail, _utc_now().isoformat()),
            )

    def resolve_session(self, raw_token: str | None) -> AuthPrincipal:
        """Resolve an active bearer token to an AuthPrincipal or raise 401."""
        if not raw_token or not raw_token.strip():
            raise AuthError("Missing bearer session token", status_code=401)
        cleaned = raw_token.strip()
        if cleaned.lower().startswith("bearer "):
            cleaned = cleaned[7:].strip()
        session_hash = _hash_token(cleaned)
        now = _utc_now()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT s.expires_at_utc, s.revoked, u.user_id, u.email, u.role, u.employee_id, u.active
                FROM sessions s
                JOIN users u ON s.user_id = u.user_id
                WHERE s.session_hash = ?
                """,
                (session_hash,),
            ).fetchone()
        if row is None or row["revoked"] != 0 or row["active"] != 1:
            raise AuthError("Invalid or revoked session token", status_code=401)
        if datetime.fromisoformat(row["expires_at_utc"]) < now:
            raise AuthError("Session token expired", status_code=401)
        return AuthPrincipal(
            user_id=row["user_id"],
            email=row["email"],
            role=row["role"],
            employee_id=row["employee_id"],
        )

    def require_role(
        self,
        raw_token: str | None,
        allowed_roles: set[str],
        target_employee_id: str | None = None,
    ) -> AuthPrincipal:
        """Enforce bearer authentication, role membership, and driver self-isolation."""
        principal = self.resolve_session(raw_token)
        if principal.role not in allowed_roles:
            raise AuthError(
                f"Role '{principal.role}' is not permitted; requires {sorted(allowed_roles)}",
                status_code=403,
            )
        if (
            principal.role == "driver"
            and target_employee_id is not None
            and principal.employee_id != target_employee_id
        ):
            raise AuthError(
                f"Driver '{principal.employee_id}' cannot access or mutate records for '{target_employee_id}'",
                status_code=403,
            )
        return principal

    def list_audit_events(self, limit: int = 200) -> list[dict[str, Any]]:
        """Return recent audit events ordered chronologically."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_events ORDER BY seq_id ASC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def count_users(self) -> int:
        """Return total number of portal users (active + inactive)."""
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
        return int(row["cnt"]) if row is not None else 0

    def needs_setup(self) -> bool:
        """Return True when zero admin users exist (fresh instance requiring first-run wizard)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM users WHERE role = 'admin' AND active = 1"
            ).fetchone()
        return int(row["cnt"] if row is not None else 0) == 0

    def list_users(self) -> list[dict[str, Any]]:
        """Return all portal users without exposing scrypt password hashes."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT user_id, email, role, employee_id, active, created_at_utc FROM users ORDER BY created_at_utc ASC, user_id ASC"
            ).fetchall()
        return [
            {
                "user_id": r["user_id"],
                "email": r["email"],
                "role": r["role"],
                "employee_id": r["employee_id"],
                "active": bool(int(r["active"])),
                "created_at_utc": r["created_at_utc"],
            }
            for r in rows
        ]

    def deactivate_user(self, user_id: str, actor_user_id: str = "system") -> bool:
        """Deactivate a user account, revoke all open sessions, and record an audit event."""
        with self._connect(immediate=True) as conn:
            cur = conn.execute("UPDATE users SET active = 0 WHERE user_id = ? AND active = 1", (user_id,))
            if cur.rowcount == 0:
                return False
            conn.execute("UPDATE sessions SET revoked = 1 WHERE user_id = ?", (user_id,))
            self._append_audit_with_conn(
                conn,
                actor_user_id,
                "admin",
                "user_deactivated",
                user_id,
                {"user_id": user_id},
            )
        return True

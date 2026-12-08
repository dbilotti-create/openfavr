"""Database configuration, dual-engine SQLite + PostgreSQL wrapper, and Alembic runner."""

from __future__ import annotations

import os
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

import psycopg
from psycopg.rows import dict_row


class DatabaseIntegrityError(Exception):
    """Unified uniqueness / foreign-key integrity violation across SQLite and PostgreSQL."""


def is_postgres_dsn(target: Path | str | None) -> bool:
    """Return True when target is a PostgreSQL connection URL."""
    if target is None or isinstance(target, Path):
        return False
    raw = str(target).strip().lower()
    return raw.startswith(("postgres://", "postgresql://", "postgresql+psycopg://"))


def normalize_postgres_dsn(target: str) -> str:
    """Normalize a PostgreSQL DSN for direct psycopg connection."""
    raw = target.strip()
    if raw.startswith("postgresql+psycopg://"):
        return "postgresql://" + raw[len("postgresql+psycopg://") :]
    if raw.startswith("postgres://"):
        return "postgresql://" + raw[len("postgres://") :]
    return raw


def normalize_sqlalchemy_url(target: Path | str) -> str:
    """Return a SQLAlchemy-compatible URL using postgresql+psycopg:// or sqlite:///."""
    if is_postgres_dsn(target):
        dsn = normalize_postgres_dsn(str(target))
        return "postgresql+psycopg://" + dsn[len("postgresql://") :]
    raw = str(target).strip()
    if raw.startswith("sqlite:"):
        return raw
    path = Path(target).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{path.as_posix()}"


@dataclass(frozen=True)
class DatabaseConfig:
    """Storage backend configuration resolved from DATABASE_URL and OPENFAVR_SQLITE_WAL."""

    backend: str
    dsn: str
    sqlite_wal: bool = False

    @classmethod
    def from_env(cls, default_sqlite_path: Path | str = "build/openfavr_portal.sqlite") -> DatabaseConfig:
        raw_url = os.environ.get("DATABASE_URL", "").strip()
        wal = os.environ.get("OPENFAVR_SQLITE_WAL", "").strip().lower() in {"1", "true", "yes"}
        if raw_url.startswith(("postgres://", "postgresql://", "postgresql+psycopg://")):
            return cls(backend="postgresql", dsn=normalize_postgres_dsn(raw_url), sqlite_wal=False)
        if raw_url.startswith("sqlite:///"):
            return cls(backend="sqlite", dsn=raw_url[len("sqlite:///") :], sqlite_wal=wal)
        return cls(backend="sqlite", dsn=str(default_sqlite_path), sqlite_wal=wal)


def adapt_sql_for_postgres(sql: str) -> str:
    """Convert SQLite '?' positional bind parameters outside quotes into PostgreSQL '%s'."""
    out: list[str] = []
    in_single = False
    i = 0
    while i < len(sql):
        ch = sql[i]
        if ch == "'":
            in_single = not in_single
            out.append(ch)
        elif ch == "%" and not in_single:
            out.append("%%")
        elif ch == "?" and not in_single:
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def adapt_ddl_for_postgres(ddl: str) -> str:
    """Translate SQLite schema DDL idioms into PostgreSQL-compatible DDL."""
    out = re.sub(r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", "SERIAL PRIMARY KEY", ddl, flags=re.IGNORECASE)
    out = re.sub(r"\bBLOB\b", "BYTEA", out, flags=re.IGNORECASE)
    return out


def _split_sql_statements(script: str) -> list[str]:
    stmts: list[str] = []
    buf: list[str] = []
    in_single = False
    for ch in script:
        if ch == "'":
            in_single = not in_single
            buf.append(ch)
        elif ch == ";" and not in_single:
            stmt = "".join(buf).strip()
            if stmt:
                stmts.append(stmt)
            buf.clear()
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        stmts.append(tail)
    return stmts


class UnifiedCursor:
    """Uniform cursor facade over sqlite3.Cursor and psycopg.Cursor."""

    def __init__(self, raw_cursor: Any, *, is_postgres: bool) -> None:
        self._cur = raw_cursor
        self._is_pg = is_postgres

    @property
    def rowcount(self) -> int:
        return int(self._cur.rowcount)

    def fetchone(self) -> Any:
        return self._cur.fetchone()

    def fetchall(self) -> list[Any]:
        return list(self._cur.fetchall())


class UnifiedConnection:
    """Dual-engine connection supporting identical SQL API on SQLite WAL and PostgreSQL."""

    def __init__(self, raw_conn: Any, *, is_postgres: bool) -> None:
        self._conn = raw_conn
        self.is_postgres = is_postgres

    def execute(self, sql: str, params: Any = ()) -> UnifiedCursor:
        sql_str = adapt_sql_for_postgres(sql) if self.is_postgres else sql
        try:
            cur = self._conn.execute(sql_str, params)
            return UnifiedCursor(cur, is_postgres=self.is_postgres)
        except (sqlite3.IntegrityError, psycopg.errors.IntegrityError) as exc:
            raise DatabaseIntegrityError(str(exc)) from exc

    def executemany(self, sql: str, seq_of_params: list[Any] | tuple[Any, ...]) -> None:
        sql_str = adapt_sql_for_postgres(sql) if self.is_postgres else sql
        try:
            if self.is_postgres:
                with self._conn.cursor() as cur:
                    cur.executemany(sql_str, seq_of_params)
            else:
                self._conn.executemany(sql_str, seq_of_params)
        except (sqlite3.IntegrityError, psycopg.errors.IntegrityError) as exc:
            raise DatabaseIntegrityError(str(exc)) from exc

    def executescript(self, script: str) -> None:
        if not self.is_postgres:
            try:
                self._conn.executescript(script)
            except sqlite3.IntegrityError as exc:
                raise DatabaseIntegrityError(str(exc)) from exc
            return
        ddl = adapt_ddl_for_postgres(script)
        for stmt in _split_sql_statements(ddl):
            try:
                self._conn.execute(stmt)
            except psycopg.errors.IntegrityError as exc:
                raise DatabaseIntegrityError(str(exc)) from exc


def open_sqlite_connection(
    db_path: Path | str,
    enable_wal: bool | None = None,
    isolation_level: str | None = "",
) -> sqlite3.Connection:
    """Open a SQLite connection with busy timeout, foreign keys, and optional WAL mode."""
    conn = sqlite3.connect(str(db_path), timeout=15.0, isolation_level=isolation_level)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA foreign_keys=ON")
    use_wal = (
        enable_wal
        if enable_wal is not None
        else os.environ.get("OPENFAVR_SQLITE_WAL", "").strip().lower() in {"1", "true", "yes"}
    )
    if use_wal:
        conn.execute("PRAGMA journal_mode=WAL")
    return conn


@contextmanager
def open_db_connection(
    db_target: Path | str,
    *,
    enable_wal: bool | None = None,
    immediate: bool = False,
) -> Iterator[UnifiedConnection]:
    """Open a dual-engine database transaction (SQLite WAL or PostgreSQL psycopg)."""
    if is_postgres_dsn(db_target):
        dsn = normalize_postgres_dsn(str(db_target))
        raw_conn = psycopg.connect(dsn, row_factory=dict_row, autocommit=False)
        try:
            uconn = UnifiedConnection(raw_conn, is_postgres=True)
            if immediate:
                uconn.execute("SELECT pg_advisory_xact_lock(78421903)")
            yield uconn
            raw_conn.commit()
        except Exception:
            try:
                raw_conn.rollback()
            except Exception:
                pass
            raise
        finally:
            raw_conn.close()
        return

    path = Path(db_target)
    path.parent.mkdir(parents=True, exist_ok=True)
    raw_conn = open_sqlite_connection(
        path,
        enable_wal=enable_wal,
        isolation_level=None if immediate else "",
    )
    try:
        uconn = UnifiedConnection(raw_conn, is_postgres=False)
        if immediate:
            raw_conn.execute("BEGIN IMMEDIATE")
        yield uconn
        if immediate:
            raw_conn.execute("COMMIT")
        else:
            raw_conn.commit()
    except Exception:
        try:
            if immediate:
                raw_conn.execute("ROLLBACK")
            else:
                raw_conn.rollback()
        except sqlite3.Error:
            pass
        raise
    finally:
        raw_conn.close()


def _resolve_alembic_paths() -> tuple[Path, Path]:
    pkg_root = Path(__file__).resolve().parents[2]
    for base in (pkg_root, Path.cwd()):
        ini = base / "alembic.ini"
        mig = base / "migrations"
        if ini.exists() and mig.exists():
            return ini, mig
    raise FileNotFoundError("alembic.ini and migrations/ directory not found")


def run_alembic_migrations(db_target: Path | str, revision: str = "head") -> str:
    """Execute Alembic schema upgrade/downgrade programmatically against SQLite or PostgreSQL."""
    from alembic import command
    from alembic.config import Config

    ini_path, mig_dir = _resolve_alembic_paths()
    sa_url = normalize_sqlalchemy_url(db_target)
    cfg = Config(str(ini_path))
    cfg.set_main_option("script_location", str(mig_dir))
    cfg.set_main_option("sqlalchemy.url", sa_url)
    if revision == "base" or revision.startswith("-"):
        command.downgrade(cfg, revision)
    else:
        command.upgrade(cfg, revision)
    return sa_url

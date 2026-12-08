"""Database configuration, SQLite WAL pragmas, and PostgreSQL SQL adaptation helpers."""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path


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
        if raw_url.startswith(("postgres://", "postgresql://")):
            return cls(backend="postgresql", dsn=raw_url, sqlite_wal=False)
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
        elif ch == "?" and not in_single:
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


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

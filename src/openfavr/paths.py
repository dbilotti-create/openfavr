"""Centralized resource & runtime path resolution across repo checkouts, wheels, and Docker."""

from __future__ import annotations

import os
import sys
from pathlib import Path


_PACKAGE_DIR = Path(__file__).resolve().parent
_REPO_ROOT = Path(__file__).resolve().parents[2]


def _first_existing(candidates: list[Path]) -> Path:
    for p in candidates:
        if p.exists():
            return p
    return candidates[0]


def resolve_snapshot_dir(explicit: Path | str | None = None, snapshot_id: str = "2026-q4-r2") -> Path:
    """Resolve the active public data snapshot directory."""
    if explicit is not None and str(explicit).strip():
        return Path(explicit)
    env_dir = os.environ.get("OPENFAVR_SNAPSHOT_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    candidates: list[Path] = []
    for sid in (snapshot_id, "2026-q4"):
        candidates.extend(
            [
                _REPO_ROOT / "data" / "snapshots" / sid,
                _PACKAGE_DIR / "_data" / "snapshots" / sid,
                Path(sys.prefix) / "share" / "openfavr" / "data" / "snapshots" / sid,
                Path.cwd() / "data" / "snapshots" / sid,
                Path("/app/data/snapshots") / sid,
            ]
        )
    return _first_existing(candidates)


def resolve_demo_dir(explicit: Path | str | None = None) -> Path:
    """Resolve the bundled 10-driver demo_fleet directory."""
    if explicit is not None and str(explicit).strip():
        return Path(explicit)
    env_dir = os.environ.get("OPENFAVR_DEMO_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return _first_existing(
        [
            _REPO_ROOT / "examples" / "demo_fleet",
            _PACKAGE_DIR / "_data" / "examples" / "demo_fleet",
            Path(sys.prefix) / "share" / "openfavr" / "examples" / "demo_fleet",
            Path.cwd() / "examples" / "demo_fleet",
            Path("/app/examples/demo_fleet"),
        ]
    )


def resolve_playbooks_dir(explicit: Path | str | None = None) -> Path:
    """Resolve the pre-built FAVR fleet policy playbooks directory."""
    if explicit is not None and str(explicit).strip():
        return Path(explicit)
    env_dir = os.environ.get("OPENFAVR_PLAYBOOKS_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return _first_existing(
        [
            _REPO_ROOT / "playbooks",
            _PACKAGE_DIR / "_data" / "playbooks",
            Path(sys.prefix) / "share" / "openfavr" / "playbooks",
            Path.cwd() / "playbooks",
            Path("/app/playbooks"),
        ]
    )


def resolve_ratebook_db(explicit: Path | str | None = None) -> Path | None:
    """Resolve optional OpenRatebook SQLite DB path from explicit argument, env, or default."""
    if explicit is not None and str(explicit).strip():
        return Path(explicit)
    env_rb = os.environ.get("OPENFAVR_RATEBOOK_DB", "").strip()
    if env_rb and Path(env_rb).exists():
        return Path(env_rb)
    default_rb = _REPO_ROOT / "build" / "openratebook_ca.sqlite"
    if default_rb.exists():
        return default_rb
    return None


def resolve_alembic_paths() -> tuple[Path, Path]:
    """Resolve alembic.ini and migrations/ across checkouts, wheel data-files, cwd, and /app."""
    candidates = [
        _REPO_ROOT,
        _PACKAGE_DIR / "_data",
        Path(sys.prefix) / "share" / "openfavr",
        Path.cwd(),
        Path("/app"),
    ]
    for base in candidates:
        ini = base / "alembic.ini"
        mig = base / "migrations"
        if ini.exists() and mig.is_dir():
            return ini, mig
    raise FileNotFoundError(
        "alembic.ini and migrations/ directory not found in package resources, sys.prefix/share/openfavr, cwd, or /app"
    )

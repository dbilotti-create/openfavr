"""Shareable pre-built FAVR fleet policy playbooks loader and validator."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from .calculator import resolve_standard_auto
from .data_loader import SnapshotStore
from .models import FavrProgramConfig


def resolve_playbooks_dir() -> Path:
    repo_dir = Path(__file__).resolve().parents[2] / "playbooks"
    if repo_dir.exists():
        return repo_dir
    return Path.cwd() / "playbooks"


def list_playbooks(playbooks_dir: Path | str | None = None) -> list[dict[str, Any]]:
    """List all pre-built YAML FAVR policy playbooks and markdown checklists."""
    base = Path(playbooks_dir) if playbooks_dir else resolve_playbooks_dir()
    if not base.exists():
        return []

    results: list[dict[str, Any]] = []
    for path in sorted(base.glob("*.yaml")):
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        cfg = FavrProgramConfig(**raw["program_config"])
        results.append(
            {
                "id": str(raw.get("id") or path.stem),
                "title": str(raw.get("title") or path.stem),
                "description": str(raw.get("description") or ""),
                "target_fleet": str(raw.get("target_fleet") or ""),
                "strict_states": list(raw.get("strict_states") or []),
                "statutory_notes": list(raw.get("statutory_notes") or []),
                "program_config": cfg.model_dump(mode="json"),
                "file": path.name,
            }
        )
    return results


def list_playbook_checklists(playbooks_dir: Path | str | None = None) -> list[str]:
    """Return filenames of Markdown checklists bundled under playbooks/."""
    base = Path(playbooks_dir) if playbooks_dir else resolve_playbooks_dir()
    if not base.exists():
        return []
    return [p.name for p in sorted(base.glob("*.md"))]


def load_playbook(
    playbook_id: str,
    store: SnapshotStore | None = None,
    playbooks_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Load and validate a fleet policy playbook, optionally checking SnapshotStore vehicle & IRS cap."""
    base = Path(playbooks_dir) if playbooks_dir else resolve_playbooks_dir()
    cleaned = playbook_id.strip()
    candidate = base / (cleaned if cleaned.endswith(".yaml") else f"{cleaned}.yaml")
    if not candidate.exists():
        for entry in list_playbooks(base):
            if entry["id"] == cleaned:
                candidate = base / entry["file"]
                break
    if not candidate.exists():
        raise FileNotFoundError(f"Playbook not found: {playbook_id}")

    raw = yaml.safe_load(candidate.read_text(encoding="utf-8")) or {}
    cfg = FavrProgramConfig(**raw["program_config"])
    out: dict[str, Any] = {
        "id": str(raw.get("id") or candidate.stem),
        "title": str(raw.get("title") or candidate.stem),
        "description": str(raw.get("description") or ""),
        "target_fleet": str(raw.get("target_fleet") or ""),
        "strict_states": list(raw.get("strict_states") or []),
        "statutory_notes": list(raw.get("statutory_notes") or []),
        "program_config": cfg.model_dump(mode="json"),
        "_config": cfg,
    }
    if store is not None:
        std_auto = resolve_standard_auto(cfg, store)
        max_cost = store.get_max_standard_auto_cost(cfg.tax_year)
        out["vehicle_msrp"] = str(std_auto.msrp)
        out["irs_max_standard_auto_cost"] = str(max_cost)
        out["irs_cost_cap_compliant"] = std_auto.msrp <= max_cost
    return out

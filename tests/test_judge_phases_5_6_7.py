"""Pytest suite for Outside Judges 12, 13 & 14 (Phases 5-7 Enterprise Platform)."""

from __future__ import annotations

from pathlib import Path

from openfavr.enterprise_judges import run_enterprise_judges_12_13_14


def test_judges_12_13_14_phases_5_6_7(tmp_path: Path) -> None:
    res = run_enterprise_judges_12_13_14(work_dir=tmp_path)
    assert res["all_passed"] is True, f"Enterprise Judges 12-14 failed: {res}"

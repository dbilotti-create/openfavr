"""Pytest wrapper for Outside Judge 17 (Multi-State DOI & Top-50 Metro Expansion)."""

from __future__ import annotations

from pathlib import Path

from openfavr.multistate_judge import run_multistate_expansion_judge


def test_judge_17_multistate_expansion(tmp_path: Path) -> None:
    res = run_multistate_expansion_judge(work_dir=tmp_path)
    assert res["all_passed"] is True, f"Outside Judge 17 failed: {res}"

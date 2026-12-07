"""Pytest suite for Outside Judge 15: Turnkey Self-Hosting Operability."""

from __future__ import annotations

from pathlib import Path

from openfavr.operability_judge import run_operability_judge


def test_judge_15_operability(tmp_path: Path) -> None:
    res = run_operability_judge(work_dir=tmp_path)
    assert res["all_passed"] is True, f"Outside Judge 15 failed: {res}"

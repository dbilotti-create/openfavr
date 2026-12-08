"""Pytest wrapper for Outside Judge 19 (Path B Carrier SERFF Parsers & State Pipeline)."""

from __future__ import annotations

from pathlib import Path

from openfavr.path_b_judge import run_path_b_carrier_parsers_judge


def test_judge_19_path_b_carrier_parsers(tmp_path: Path) -> None:
    res = run_path_b_carrier_parsers_judge(work_dir=tmp_path)
    assert res["all_passed"] is True, f"Outside Judge 19 failed: {res}"

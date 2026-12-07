"""Pytest wrapper for Outside Judge 16 (Milestones M3 & M4)."""

from openfavr.m3_m4_judge import run_m3_m4_judge


def test_judge_16_m3_m4_deliverables() -> None:
    res = run_m3_m4_judge()
    assert res["all_passed"] is True, res

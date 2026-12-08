"""Pytest wrapper for Outside Judge 18 (100% US ZIP Census ZCTA & CBSA Backbone)."""

from __future__ import annotations

from pathlib import Path

from openfavr.zip_geo_judge import run_zip_geo_backbone_judge


def test_judge_18_full_zip_geo_backbone(tmp_path: Path) -> None:
    res = run_zip_geo_backbone_judge(work_dir=tmp_path)
    assert res["all_passed"] is True, f"Outside Judge 18 failed: {res}"

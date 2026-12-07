"""Pytest suite for Outside Judge 10 (Rung 3 Enterprise Controls & Self-Hosting)."""

from __future__ import annotations

from click.testing import CliRunner

from openfavr.cli import main
from openfavr.crypto import PiiVault
from openfavr.rung3_judge import run_rung3_enterprise_judge


def test_judge_10_rung3_enterprise_controls(tmp_path) -> None:
    report = run_rung3_enterprise_judge(work_dir=tmp_path)
    assert report["all_passed"] is True, f"Outside Judge 10 failed: {report}"


def test_rung3_cli_commands(tmp_path) -> None:
    runner = CliRunner()

    key_res = runner.invoke(main, ["deploy", "generate-pii-key"])
    assert key_res.exit_code == 0, key_res.output
    vault = PiiVault(key_res.output.strip())
    assert vault.decrypt_text(vault.encrypt_text("test-vin")) == "test-vin"

    snap_dir = tmp_path / "2027-q1"
    ref_res = runner.invoke(
        main,
        ["refresh-data", "--out", str(snap_dir), "--snapshot-id", "2027-q1", "--offline"],
    )
    assert ref_res.exit_code == 0, ref_res.output
    assert (snap_dir / "manifest.json").exists()

    sign_dir = tmp_path / "signoff"
    sign_res = runner.invoke(
        main,
        [
            "signoff-pack",
            "--config",
            "examples/demo_fleet/program.yaml",
            "--roster",
            "examples/demo_fleet/roster.csv",
            "--out",
            str(sign_dir),
        ],
    )
    assert sign_res.exit_code == 0, sign_res.output
    assert (sign_dir / "cpa_prelaunch_signoff_binder.pdf").exists()

"""Smoke tests for FastAPI web endpoints (direct sync & OpenAPI checks) and Click CLI commands."""

from __future__ import annotations

from pathlib import Path

from click.testing import CliRunner

from openfavr.cli import main as cli_main
from openfavr.web import (
    EvaluateRequest,
    ExportPackRequest,
    ValidateLogsRequest,
    api_demo,
    api_evaluate,
    api_export_pack,
    api_validate_logs,
    api_vehicles,
    app,
    templates,
)


def test_web_endpoints(tmp_path: Path) -> None:
    schema = app.openapi()
    for route_path in ("/api/vehicles", "/api/demo", "/api/evaluate", "/api/validate-logs", "/api/export-pack"):
        assert route_path in schema["paths"]

    html = templates.get_template("index.html").render()
    assert "OpenFAVR" in html

    veh = api_vehicles()
    assert len(veh["vehicles"]) >= 10

    demo = api_demo()
    assert len(demo["employees"]) == 10

    ev = api_evaluate(
        EvaluateRequest(
            program=demo["program"],
            employees=demo["employees"],
            declarations=demo["declarations"],
            trips=demo["trips"],
        )
    )
    assert ev["compliance"]["plan_compliant"] is True
    assert ev["compliance"]["qualifying_covered_count"] == 10

    logs = api_validate_logs(
        ValidateLogsRequest(
            csv_text=(
                "trip_id,employee_id,trip_date,submitted_date,origin,destination,business_purpose,miles,classification\n"
                "L1,EMP001,2026-04-01,2026-04-04,SF,SJ,Customer QBR,45,business\n"
                "L2,EMP001,2026-01-01,2026-04-15,SF,OAK,Late trip,20,business\n"
            )
        )
    )
    assert logs["valid_trip_count"] == 1
    assert logs["rejected_trip_count"] == 1

    exp = api_export_pack(
        ExportPackRequest(
            program=demo["program"],
            employees=demo["employees"],
            declarations=demo["declarations"],
            trips=demo["trips"],
            output_dir=str(tmp_path / "web_pack"),
        )
    )
    assert (tmp_path / "web_pack" / "manifest.json").exists()
    assert len(exp["files"]) >= 25


def test_cli_commands(tmp_path: Path) -> None:
    runner = CliRunner()
    demo = Path(__file__).resolve().parents[1] / "examples" / "demo_fleet"
    out_dir = tmp_path / "cli_pack"

    res_build = runner.invoke(cli_main, [
        "build",
        "--config", str(demo / "program.yaml"),
        "--roster", str(demo / "roster.csv"),
        "--declarations", str(demo / "declarations.json"),
        "--logs", str(demo / "mileage_logs.csv"),
        "--out", str(out_dir),
    ])
    assert res_build.exit_code == 0, res_build.output
    assert (out_dir / "manifest.json").exists()
    assert (out_dir / "payroll_export.csv").exists()

    res_val = runner.invoke(cli_main, [
        "validate-logs",
        "--logs", str(demo / "mileage_logs.csv"),
        "--roster", str(demo / "roster.csv"),
        "--config", str(demo / "program.yaml"),
        "--declarations", str(demo / "declarations.json"),
    ])
    assert res_val.exit_code == 0, res_val.output
    assert "Rejected trips: 2" in res_val.output

    res_cmp = runner.invoke(cli_main, [
        "compare",
        "--config", str(demo / "program.yaml"),
        "--roster", str(demo / "roster.csv"),
    ])
    assert res_cmp.exit_code == 0, res_cmp.output
    assert "Savings vs Flat Allowance" in res_cmp.output

    res_judge = runner.invoke(cli_main, ["judge", "--trials", "1000"])
    assert res_judge.exit_code == 0, res_judge.output
    assert '"all_passed": true' in res_judge.output

"""Pytest suite for Outside Judge 11: Move 37 CFO X-Ray, Zero-Login Driver Ops & Production Security."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from click.testing import CliRunner

from openfavr.cli import main
from openfavr.driver_inbox import build_sample_driver_email
from openfavr.move37_judge import run_move37_and_frictionless_judge
from openfavr.portal import FavrPortalService
from openfavr.models import Employee, FavrProgramConfig, Locality


def test_judge_11_move37_and_frictionless_ops(tmp_path: Path) -> None:
    res = run_move37_and_frictionless_judge(work_dir=tmp_path)
    assert res["all_passed"] is True, f"Outside Judge 11 failed: {res}"


def test_move37_cli_and_email_ingest_cli(tmp_path: Path) -> None:
    runner = CliRunner()

    csv_path = tmp_path / "flat_fleet.csv"
    csv_path.write_text(
        "employee_id,name,city,state,zip_code,hire_date,annual_miles,current_monthly_allowance\n"
        "C1,Rep 1,San Francisco,CA,94107,2026-01-01,15000,700.00\n"
        "C2,Rep 2,Los Angeles,CA,90012,2026-01-01,15000,700.00\n"
        "C3,Rep 3,Dallas,TX,75201,2026-01-01,15000,700.00\n"
        "C4,Rep 4,Chicago,IL,60607,2026-01-01,15000,700.00\n"
        "C5,Rep 5,Denver,CO,80202,2026-01-01,15000,700.00\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "cutover"
    xr_res = runner.invoke(
        main,
        ["xray", "run", "--csv", str(csv_path), "--mode", "flat_allowance", "--out", str(out_dir)],
    )
    assert xr_res.exit_code == 0, xr_res.output
    assert (out_dir / "board_switching_brief.pdf").exists()
    assert (out_dir / "program.yaml").exists()

    portal_db = tmp_path / "cli_portal.sqlite"
    boot = runner.invoke(
        main,
        ["portal", "bootstrap-admin", "--db", str(portal_db), "--email", "adm@co.com", "--password", "Pw123456!"],
    )
    assert boot.exit_code == 0, boot.output

    svc = FavrPortalService(portal_db)
    tok, _ = svc.auth.authenticate_password("adm@co.com", "Pw123456!")
    svc.setup_program_and_roster(
        tok,
        "MAIN",
        FavrProgramConfig(program_name="CLI Test", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026"),
        [
            Employee(
                employee_id="D1",
                name="CLI Driver",
                residence=Locality(city="Dallas", state="TX", zip_code="75201"),
                driving_territory=Locality(city="Dallas", state="TX", zip_code="75201"),
                hire_date=date(2026, 1, 1),
            )
        ],
    )
    act = svc.issue_driver_action_link(tok, "D1", "email_in_mileage")
    eml_path = tmp_path / "mileiq.eml"
    eml_path.write_bytes(
        build_sample_driver_email(
            to_addr=act["email_in_address"],
            from_addr="d1@co.com",
            subject="Miles",
            attachments=[
                (
                    "trips.csv",
                    "text/csv",
                    b"Start Date,End Date,Category,Miles,Start Location,End Location,Purpose\n"
                    b"2026-02-10,2026-02-10,Business,120.0,Dallas,Fort Worth,Site visit\n",
                )
            ],
        )
    )
    ing = runner.invoke(main, ["portal", "ingest-email", "--db", str(portal_db), "--eml", str(eml_path)])
    assert ing.exit_code == 0, ing.output
    assert '"valid_trip_count": 1' in ing.output

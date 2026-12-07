"""Outside Judge 9 & Rung 2 tests: RBAC, Magic-Link, Dec-Page PDF, 30/60-Day Clocks & Portal Endpoints."""

from __future__ import annotations

import base64
from datetime import date
from pathlib import Path

from click.testing import CliRunner

from openfavr.cli import main as cli_main
from openfavr.dec_page_parser import compute_vin_with_check_digit, generate_sample_dec_page_pdf
from openfavr.models import Employee, FavrProgramConfig, Locality
from openfavr.portal import FavrPortalService
from openfavr.portal_judge import run_portal_e2e_judge
from openfavr.web import (
    MagicLinkExchangeRequest,
    MagicLinkRequest,
    PortalSection606Request,
    api_portal_auditor_bundle,
    api_portal_clocks,
    api_portal_driver_section_606,
    api_portal_exchange,
    api_portal_magic_link,
    app,
    templates,
)


def test_judge_9_portal_e2e_and_rbac(tmp_path: Path) -> None:
    res = run_portal_e2e_judge(work_dir=tmp_path)
    print(f"\n[Judge 9 Portal E2E & RBAC] {res}")
    assert res["rbac_red_team_passed"] is True
    assert res["dec_page_parser_passed"] is True
    assert res["clocks_passed"] is True
    assert res["gl_balanced"] is True
    assert res["tamper_detected"] is True
    assert res["all_passed"] is True


def test_portal_web_routes_and_cli(tmp_path: Path) -> None:
    schema = app.openapi()
    for path in (
        "/api/portal/auth/magic-link",
        "/api/portal/auth/exchange",
        "/api/portal/driver/section-606",
        "/api/portal/driver/mileage-csv",
        "/api/portal/driver/shortfall-claim",
        "/api/portal/admin/review-claim",
        "/api/portal/admin/close-month",
        "/api/portal/clocks",
        "/api/portal/auditor/bundle",
    ):
        assert path in schema["paths"]

    portal_html = templates.get_template("portal.html").render()
    assert "OpenFAVR Self-Service Portal" in portal_html

    db_file = str(tmp_path / "web_portal.sqlite")
    svc = FavrPortalService(db_file)
    svc.auth.create_user("ADM", "admin@test.com", "admin")
    svc.auth.create_user("DRV1", "d1@test.com", "driver", employee_id="E1")
    svc.auth.create_user("AUD1", "aud@test.com", "auditor")

    adm_ml = api_portal_magic_link(MagicLinkRequest(email="admin@test.com", db_path=db_file))
    adm_ex = api_portal_exchange(MagicLinkExchangeRequest(magic_token=adm_ml["magic_token"], db_path=db_file))
    adm_tok = f"Bearer {adm_ex['session_token']}"

    svc.setup_program_and_roster(
        adm_tok,
        "MAIN",
        FavrProgramConfig(program_name="Web Test", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026"),
        [
            Employee(
                employee_id="E1",
                name="Driver One",
                residence=Locality(city="San Francisco", state="CA", zip_code="94107"),
                driving_territory=Locality(city="San Francisco", state="CA", zip_code="94107"),
                hire_date=date(2026, 1, 1),
            )
        ],
    )

    drv_ml = api_portal_magic_link(MagicLinkRequest(email="d1@test.com", db_path=db_file))
    drv_ex = api_portal_exchange(MagicLinkExchangeRequest(magic_token=drv_ml["magic_token"], db_path=db_file))
    drv_tok = f"Bearer {drv_ex['session_token']}"

    vin = compute_vin_with_check_digit("1HGCV1F10LA000001")
    pdf_b64 = base64.b64encode(
        generate_sample_dec_page_pdf(
            None, "TestIns", "P-1", "Driver One", vin, date(2026, 1, 1), date(2026, 12, 31)
        )
    ).decode("ascii")
    onb = api_portal_driver_section_606(
        PortalSection606Request(
            program_id="MAIN",
            employee_id="E1",
            vin=vin,
            make="Toyota",
            model="RAV4",
            model_year=2025,
            purchase_or_cap_cost="31500.00",
            odometer_reading=10000,
            dec_page_pdf_b64=pdf_b64,
            signer_name="Driver One",
            db_path=db_file,
        ),
        authorization=drv_tok,
    )
    assert onb["vin_valid"] is True

    aud_ml = api_portal_magic_link(MagicLinkRequest(email="aud@test.com", db_path=db_file))
    aud_ex = api_portal_exchange(MagicLinkExchangeRequest(magic_token=aud_ml["magic_token"], db_path=db_file))
    aud_tok = f"Bearer {aud_ex['session_token']}"

    clocks = api_portal_clocks(program_id="MAIN", as_of_date="2026-07-15", db_path=db_file, authorization=aud_tok)
    assert clocks["report"]["active_employee_count"] == 1
    bundle = api_portal_auditor_bundle(program_id="MAIN", tax_year=2026, db_path=db_file, authorization=aud_tok)
    assert bundle["audit_chain_intact"] is True

    runner = CliRunner()
    cli_res = runner.invoke(cli_main, ["portal", "judge-e2e"])
    assert cli_res.exit_code == 0, cli_res.output
    assert '"all_passed": true' in cli_res.output

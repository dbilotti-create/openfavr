"""Rung 2 (v0.4.0) tests: Strict-state drift, T-5d pre-close, exception-only close, paycheck tie-out, & Driver PWA."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from openfavr.autonomous_close import (
    execute_exception_only_close,
    reconcile_post_paycheck_batch,
    run_preclose_t5_dry_run,
)
from openfavr.calculator import calculate_driver_rate
from openfavr.cli import main as cli_main
from openfavr.data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotStore
from openfavr.dec_page_parser import (
    compute_vin_with_check_digit,
    generate_sample_dec_page_pdf,
    parse_insurance_dec_page_pdf,
)
from openfavr.drift import evaluate_empirical_insurance_drift
from openfavr.models import Employee, FavrProgramConfig, Locality, q_cent
from openfavr.portal import FavrPortalService
from openfavr.vin_decoder import NhtsaVpicClient
from openfavr.web import app
from openfavr.worker import run_worker_cycle


def _admin_bearer(svc: FavrPortalService, email: str = "adm@test.com") -> str:
    ml = svc.auth.issue_magic_link(email)
    tok, _ = svc.auth.exchange_magic_link(ml)
    return f"Bearer {tok}"


def _make_fleet(
    count: int = 5,
    *,
    state: str = "TX",
    city: str = "Dallas",
    zip_code: str = "75201",
    prefix: str = "MAIN",
) -> list[Employee]:
    return [
        Employee(
            employee_id=f"{prefix}_E{i}",
            name=f"Driver {prefix}_{i}",
            residence=Locality(city=city, state=state, zip_code=zip_code),
            driving_territory=Locality(city=city, state=state, zip_code=zip_code),
            hire_date=date(2025, 1, 1),
        )
        for i in range(1, count + 1)
    ]


class _FakeMailer:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    def send_email(self, to_email: str, subject: str, body: str) -> dict[str, str]:
        self.sent.append((to_email, subject, body))
        return {"to": to_email, "subject": subject, "status": "sent"}


class _FakeSlack:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def send_message(self, text: str) -> dict[str, str]:
        self.messages.append(text)
        return {"status": "sent"}


def _onboard_driver(
    svc: FavrPortalService,
    tok: str,
    emp: Employee,
    vin: str,
    tmp_path: Path,
    *,
    submitted_date: date = date(2026, 1, 5),
    exp_date: date = date(2026, 12, 31),
    annual_premium: Decimal | None = None,
    six_month_premium: Decimal | None = None,
) -> dict[str, object]:
    pdf_bytes = generate_sample_dec_page_pdf(
        tmp_path / f"dec_{emp.employee_id}.pdf",
        carrier="Progressive",
        policy_number=f"POL-{emp.employee_id}",
        named_insured=emp.name,
        vin=vin,
        effective_date=date(2026, 1, 1),
        expiration_date=exp_date,
        annual_premium=annual_premium,
        six_month_premium=six_month_premium,
    )
    return svc.driver_onboard_section_606(
        tok,
        program_id="MAIN",
        employee_id=emp.employee_id,
        vin=vin,
        make="Toyota",
        model="RAV4",
        model_year=2025,
        purchase_or_cap_cost=Decimal("31500.00"),
        cost_as_new=Decimal("33900.00"),
        odometer_reading=12000,
        dec_page_pdf_bytes=pdf_bytes,
        signer_name=emp.name,
        submitted_date=submitted_date,
        coverage_start_date=date(2026, 1, 1),
    )


def _log_trip(svc: FavrPortalService, tok: str, emp_id: str, trip_date: date = date(2026, 1, 12), miles: Decimal = Decimal("450.00")) -> None:
    svc.driver_log_single_trip(
        tok,
        program_id="MAIN",
        employee_id=emp_id,
        trip_date=trip_date,
        origin="HQ",
        destination="Client Site",
        business_purpose="Field visit",
        miles=miles,
        submitted_date=trip_date,
    )


def test_dec_page_premium_parsing_and_strict_state_drift(tmp_path: Path) -> None:
    """Rung 2 Step 2.1: 6-month & annual Dec-Page premiums drive >10% strict-state drift detection."""
    vin_6m = compute_vin_with_check_digit("2T3P1RFV0SW000001")
    pdf_6m = generate_sample_dec_page_pdf(
        tmp_path / "six_month.pdf",
        carrier="GEICO",
        policy_number="POL-6M",
        named_insured="CA Driver",
        vin=vin_6m,
        effective_date=date(2026, 1, 1),
        expiration_date=date(2026, 7, 1),
        six_month_premium=Decimal("3400.00"),
    )
    ext_6m = parse_insurance_dec_page_pdf(pdf_6m, as_of_date=date(2026, 1, 15))
    assert ext_6m.policy_term_months == 6
    assert ext_6m.reported_premium == Decimal("3400.00")
    assert ext_6m.annualized_premium == Decimal("6800.00")

    svc = FavrPortalService(tmp_path / "drift.sqlite")
    svc.auth.create_user("ADM", "adm@test.com", "admin")
    tok = _admin_bearer(svc)
    prog = FavrProgramConfig(program_name="CA Fleet", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    emps = _make_fleet(5, state="CA", city="San Francisco", zip_code="94107", prefix="CA")
    svc.setup_program_and_roster(tok, "MAIN", prog, emps)

    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    modeled_ann = calculate_driver_rate(prog, emps[0], store).breakdown.annual_insurance

    # Onboard E1 with +30% empirical spike; E2..E5 aligned within 2%
    for idx, emp in enumerate(emps):
        vin = compute_vin_with_check_digit(f"2T3P1RFV0SW{idx + 10:06d}")
        if idx == 0:
            six_m = q_cent((modeled_ann * Decimal("1.30")) / Decimal("2"))
            _onboard_driver(svc, tok, emp, vin, tmp_path, exp_date=date(2026, 7, 1), six_month_premium=six_m)
        else:
            _onboard_driver(svc, tok, emp, vin, tmp_path, annual_premium=modeled_ann)

    rep = evaluate_empirical_insurance_drift(svc.ledger, "MAIN", store, as_of_date=date(2026, 1, 27))
    assert rep.evaluated_drivers == 5
    assert rep.flagged_driver_ids == ["CA_E1"]
    assert rep.strict_state_flagged_ids == ["CA_E1"]
    assert rep.total_monthly_underpriced_gap > Decimal("0.00")
    assert any("PAGA" in rec or "Strict-state" in rec for rec in rep.recommendations)


def test_t5d_preclose_targeted_nudges_dedup_and_auto_approval(tmp_path: Path) -> None:
    """Rung 2 Step 2.3a: T-5d nudges only non-compliant drivers, deduplicates repeats, then auto-approves."""
    svc = FavrPortalService(tmp_path / "preclose.sqlite")
    svc.auth.create_user("ADM", "adm@test.com", "admin")
    tok = _admin_bearer(svc)
    prog = FavrProgramConfig(program_name="TX Fleet", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    emps = _make_fleet(5, prefix="TX")
    svc.setup_program_and_roster(tok, "MAIN", prog, emps)

    # E1..E4 fully compliant; E5 missing both Dec Page & mileage
    for idx, emp in enumerate(emps[:4]):
        vin = compute_vin_with_check_digit(f"1FA6P8CF0R5{idx + 1:06d}")
        _onboard_driver(svc, tok, emp, vin, tmp_path, annual_premium=Decimal("1800.00"))
        _log_trip(svc, tok, emp.employee_id, date(2026, 1, 10))

    mailer = _FakeMailer()
    slack = _FakeSlack()
    emails = {e.employee_id: f"{e.employee_id.lower()}@fleet.test" for e in emps}

    r1 = run_preclose_t5_dry_run(
        svc,
        tok,
        "2026-01",
        as_of_date=date(2026, 1, 27),
        email_sender=mailer,
        slack_sender=slack,
        driver_emails=emails,
    )
    assert r1["auto_approved"] is False
    assert r1["status"] == "exception_required"
    assert {n["employee_id"] for n in r1["nudges"]} == {"TX_E5"}
    assert {n["action_type"] for n in r1["nudges"]} == {"section_606_upload", "mileage_upload"}
    assert r1["controller_notified"] is True
    assert len(slack.messages) == 1

    # Second T-5d run must not spam TX_E5 again
    r2 = run_preclose_t5_dry_run(
        svc,
        tok,
        "2026-01",
        as_of_date=date(2026, 1, 28),
        email_sender=mailer,
        slack_sender=slack,
        driver_emails=emails,
    )
    assert r2["nudges"] == []
    assert r2["nudges_deduped"] == 2

    # Bring TX_E5 into compliance -> auto_approved=True, zero controller escalation
    vin5 = compute_vin_with_check_digit("1FA6P8CF0R5000099")
    _onboard_driver(svc, tok, emps[4], vin5, tmp_path, annual_premium=Decimal("1800.00"))
    _log_trip(svc, tok, "TX_E5", date(2026, 1, 28))

    slack_clean = _FakeSlack()
    r3 = run_preclose_t5_dry_run(
        svc,
        tok,
        "2026-01",
        as_of_date=date(2026, 1, 29),
        slack_sender=slack_clean,
    )
    assert r3["auto_approved"] is True
    assert r3["status"] == "auto_approved"
    assert r3["exceptions"] == []
    assert r3["controller_notified"] is False
    assert slack_clean.messages == []


def test_exception_only_close_gate_blocks_and_overrides(tmp_path: Path) -> None:
    """Rung 2 Step 2.3b: Exception-only close halts on strict-state drift unless controller_override=True."""
    svc = FavrPortalService(tmp_path / "gate.sqlite")
    svc.auth.create_user("ADM", "adm@test.com", "admin")
    tok = _admin_bearer(svc)
    prog = FavrProgramConfig(program_name="CA Gate", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    emps = _make_fleet(5, state="CA", city="San Francisco", zip_code="94107", prefix="CA")
    svc.setup_program_and_roster(tok, "MAIN", prog, emps)
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    modeled = calculate_driver_rate(prog, emps[0], store).breakdown.annual_insurance

    for idx, emp in enumerate(emps):
        vin = compute_vin_with_check_digit(f"1HGCM82633A{idx + 10:06d}")
        prem = q_cent(modeled * Decimal("1.40")) if idx == 0 else modeled
        _onboard_driver(svc, tok, emp, vin, tmp_path, annual_premium=prem)
        _log_trip(svc, tok, emp.employee_id, date(2026, 1, 14))

    blocked = execute_exception_only_close(
        svc,
        tok,
        "2026-01",
        as_of_date=date(2026, 1, 27),
        export_dir=tmp_path / "exports",
        controller_override=False,
    )
    assert blocked["sealed"] is False
    assert blocked["status"] == "exception_required"
    assert any(e["code"] == "STRICT_STATE_DRIFT_OVER_THRESHOLD" for e in blocked["exceptions"])
    assert svc.ledger.list_period_closes() == []

    overridden = execute_exception_only_close(
        svc,
        tok,
        "2026-01",
        as_of_date=date(2026, 1, 27),
        export_dir=tmp_path / "exports",
        controller_override=True,
    )
    assert overridden["sealed"] is True
    assert overridden["status"] == "sealed"
    assert overridden["controller_override"] is True
    assert len(svc.ledger.list_period_closes()) == 1


def test_post_paycheck_reconciliation_match_and_variance(tmp_path: Path) -> None:
    """Rung 2 Step 2.3c: Post-paycheck batch reconciliation verifies $0.00 tie-out and catches cent variances."""
    svc = FavrPortalService(tmp_path / "recon.sqlite")
    svc.auth.create_user("ADM", "adm@test.com", "admin")
    tok = _admin_bearer(svc)
    prog = FavrProgramConfig(program_name="Paycheck Plan", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    emps = _make_fleet(5, prefix="TX")
    svc.setup_program_and_roster(tok, "MAIN", prog, emps)
    for idx, emp in enumerate(emps):
        vin = compute_vin_with_check_digit(f"1FA6P8CF0R5{idx + 20:06d}")
        _onboard_driver(svc, tok, emp, vin, tmp_path, annual_premium=Decimal("1800.00"))
        _log_trip(svc, tok, emp.employee_id, date(2026, 1, 14))

    auto_sealed = execute_exception_only_close(
        svc, tok, "2026-01", as_of_date=date(2026, 1, 27), export_dir=tmp_path / "exports"
    )
    assert auto_sealed["sealed"] is True

    items = svc.ledger.list_period_line_items("2026-01")
    csv_lines = ["employee_id,paid_tax_free,paid_taxable"]
    for row in items:
        tx = q_cent(Decimal(row["taxable_high_mileage_wages"]) + Decimal(row["taxable_noncompliant_excess"]))
        csv_lines.append(f"{row['employee_id']},{row['tax_free_reimbursement']},{tx}")

    matched = reconcile_post_paycheck_batch(svc, tok, "2026-01", "gusto", "\n".join(csv_lines), batch_ref="G-2026-01")
    assert matched["status"] == "matched"
    assert matched["net_delta"] == "0.00"
    assert matched["suggested_adjustments"] == []

    # Underpay TX_E2 by $25.00
    bad_rows = [dict(employee_id=r["employee_id"], paid_tax_free=r["tax_free_reimbursement"], paid_taxable="0.00") for r in items]
    for r in bad_rows:
        tx_orig = next(
            q_cent(Decimal(x["taxable_high_mileage_wages"]) + Decimal(x["taxable_noncompliant_excess"]))
            for x in items
            if x["employee_id"] == r["employee_id"]
        )
        r["paid_taxable"] = str(tx_orig)
        if r["employee_id"] == "TX_E2":
            r["paid_tax_free"] = str(q_cent(Decimal(r["paid_tax_free"]) - Decimal("25.00")))

    var = reconcile_post_paycheck_batch(svc, tok, "2026-01", "gusto", bad_rows, batch_ref="G-2026-01-VAR")
    assert var["status"] == "variance_detected"
    assert var["net_delta"] == "-25.00"
    assert len(var["suggested_adjustments"]) == 1
    assert var["suggested_adjustments"][0]["employee_id"] == "TX_E2"
    assert var["suggested_adjustments"][0]["tax_free_delta"] == "25.00"
    assert len(svc.ledger.list_paycheck_reconciliations("2026-01")) == 2


def test_zero_install_driver_pwa_vin_decode_quick_trip_and_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rung 2 Step 2.4: Driver PWA shell, VIN auto-fill, 1-tap trip endpoint, and autonomous REST endpoints."""
    db_file = tmp_path / "pwa.sqlite"
    monkeypatch.setenv("OPENFAVR_PRODUCTION", "0")
    monkeypatch.setenv("OPENFAVR_PORTAL_DB", str(db_file))
    svc = FavrPortalService(db_file)
    svc.auth.create_user("ADM", "adm@test.com", "admin")
    tok = _admin_bearer(svc)
    prog = FavrProgramConfig(program_name="PWA Plan", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    emps = _make_fleet(5, prefix="PWA")
    svc.setup_program_and_roster(tok, "MAIN", prog, emps)
    for idx, emp in enumerate(emps):
        vin = compute_vin_with_check_digit(f"2T3P1RFV0TW{idx + 30:06d}")
        _onboard_driver(svc, tok, emp, vin, tmp_path, annual_premium=Decimal("1800.00"))

    client = TestClient(app)
    r_man = client.get("/manifest.webmanifest")
    assert r_man.status_code == 200
    assert r_man.json()["name"] == "OpenFAVR Driver"

    r_sw = client.get("/sw.js")
    assert r_sw.status_code == 200 and "skipWaiting" in r_sw.text

    link_606 = svc.issue_driver_action_link(tok, "PWA_E1", "section_606_upload")
    r_html = client.get(f"/action/{link_606['action_token']}")
    assert r_html.status_code == 200
    for marker in ("/manifest.webmanifest", 'id="btnDecodeVin"', 'id="costAsNew"', 'id="btnLogQuickTrip"', 'id="btnSubmitAction"'):
        assert marker in r_html.text

    # Populate NHTSA vPIC cache via mock transport, then verify zero-login decode-vin API without consuming token
    test_vin = compute_vin_with_check_digit("2T3P1RFV0RW099999")
    mock_transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            json={
                "Results": [
                    {
                        "ModelYear": "2026",
                        "Make": "TOYOTA",
                        "Model": "RAV4",
                        "Trim": "LE AWD",
                        "BodyClass": "Sport Utility Vehicle (SUV)",
                        "FuelTypePrimary": "Gasoline",
                        "FuelTypeSecondary": "Electric",
                        "ElectrificationLevel": "HEV",
                        "DriveType": "AWD",
                        "ErrorCode": "0",
                    }
                ]
            },
        )
    )
    NhtsaVpicClient(db_file, transport=mock_transport).decode_vin(test_vin, store=SnapshotStore(DEFAULT_SNAPSHOT_DIR))
    r_vin = client.get(f"/api/action/{link_606['action_token']}/decode-vin?vin={test_vin}")
    assert r_vin.status_code == 200
    vin_data = r_vin.json()
    assert vin_data["make"] == "TOYOTA"
    assert vin_data["model"] == "RAV4"
    assert Decimal(vin_data["estimated_cost_as_new"]) > Decimal("30000.00")

    # 1-tap quick-trip via single-use mileage_upload token (preserves token on rejected future date; consumes on valid)
    link_trip = svc.issue_driver_action_link(tok, "PWA_E1", "mileage_upload")
    today_str = date.today().isoformat()
    r_qt = client.post(
        f"/api/action/{link_trip['action_token']}/quick-trip",
        json={
            "trip_date": today_str,
            "origin": "Home Office",
            "destination": "Client Hub",
            "business_purpose": "Quarterly account review",
            "miles": "32.5",
        },
    )
    assert r_qt.status_code == 200
    assert r_qt.json()["accepted"] is True
    assert r_qt.json()["token_consumed"] is True

    # Replay must now return 401
    r_replay = client.post(
        f"/api/action/{link_trip['action_token']}/quick-trip",
        json={
            "trip_date": today_str,
            "origin": "Home Office",
            "destination": "Client Hub",
            "business_purpose": "Duplicate",
            "miles": "10.0",
        },
    )
    assert r_replay.status_code == 401

    # Admin REST endpoints for autonomous drift & preclose
    headers = {"Authorization": tok}
    r_drift = client.get("/api/portal/admin/autonomous/drift?program_id=MAIN&as_of_date=2026-01-27", headers=headers)
    assert r_drift.status_code == 200
    assert r_drift.json()["evaluated_drivers"] == 5

    r_pre = client.post(
        "/api/portal/admin/autonomous/preclose",
        headers=headers,
        json={"program_id": "MAIN", "period_ym": "2026-01", "as_of_date": "2026-01-27"},
    )
    assert r_pre.status_code == 200
    assert "auto_approved" in r_pre.json()

    r_portal = client.get("/portal")
    assert r_portal.status_code == 200
    for marker in ('id="secAutonomous"', 'id="btnAutoDrift"', 'id="btnAutoPreclose"', 'id="btnAutoClose"', 'id="btnAutoReconcile"'):
        assert marker in r_portal.text


def test_worker_autonomous_preclose_trigger_and_cli(tmp_path: Path) -> None:
    """Rung 2 Step 2.5: Worker executes T-5d pre-close near month end and CLI exposes autonomous commands."""
    db_file = tmp_path / "worker_auto.sqlite"
    svc = FavrPortalService(db_file)
    svc.auth.create_user("ADM", "adm@test.com", "admin")
    tok = _admin_bearer(svc)
    prog = FavrProgramConfig(program_name="Worker Plan", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    emps = _make_fleet(5, prefix="WK")
    svc.setup_program_and_roster(tok, "MAIN", prog, emps)
    for idx, emp in enumerate(emps):
        vin = compute_vin_with_check_digit(f"1FA6P8CF0R5{idx + 40:06d}")
        _onboard_driver(svc, tok, emp, vin, tmp_path, annual_premium=Decimal("1800.00"))
        _log_trip(svc, tok, emp.employee_id, date(2026, 1, 14))

    # Earlier in month (T-11d): does NOT trigger pre-close
    w_early = run_worker_cycle(
        db_path=db_file,
        as_of_date=date(2026, 1, 20),
        enable_autonomous_preclose=True,
    )
    assert w_early["autonomous_preclose"] is None

    # Inside T-5d window: triggers pre-close and returns auto_approved=True
    w_t4 = run_worker_cycle(
        db_path=db_file,
        as_of_date=date(2026, 1, 27),
        enable_autonomous_preclose=True,
    )
    assert w_t4["autonomous_preclose"] is not None
    assert w_t4["autonomous_preclose"]["auto_approved"] is True
    assert w_t4["autonomous_preclose"]["status"] == "auto_approved"

    runner = CliRunner()
    res_help = runner.invoke(cli_main, ["autonomous", "--help"])
    assert res_help.exit_code == 0
    for cmd_name in ("preclose", "drift", "reconcile"):
        assert cmd_name in res_help.output

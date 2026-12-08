"""Outside Judge 11: Move 37 X-Ray, Zero-Login Driver Ops, Self-Healing §2802 & Production Security."""

from __future__ import annotations

import os
import tempfile
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pymupdf
from fastapi import HTTPException

from .auth import AuthError
from .clocks import dispatch_alerts, evaluate_compliance_clocks
from .crypto import PiiVault
from .data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotStore
from .dec_page_parser import compute_vin_with_check_digit, generate_sample_dec_page_pdf
from .driver_inbox import build_sample_driver_email
from .exporters import export_gl_journal_csv
from .models import Employee, FavrProgramConfig, Locality, VehicleDeclaration
from .notify import SlackWebhookSender, SmtpConfig, SmtpEmailSender
from .openratebook.multistate import ingest_state_doi_csv
from .portal import FavrPortalService
from .web import (
    MagicLinkRequest,
    api_portal_magic_link,
    app,
    auth_rate_limiter,
    templates,
)
from .xray import export_xray_cutover_pack, run_shadow_xray


REPO_ROOT = Path(__file__).resolve().parents[2]
REAL_CA_RATEBOOK = REPO_ROOT / "build" / "openratebook_ca.sqlite"


def run_move37_and_frictionless_judge(work_dir: Path | str | None = None) -> dict[str, Any]:
    """Run Outside Judge 11 verifying Move 37, Move 2, and Phase 4 production security."""
    if work_dir is None:
        with tempfile.TemporaryDirectory(prefix="openfavr_judge11_") as tmp:
            return _run_in_dir(Path(tmp))
    return _run_in_dir(Path(work_dir))


def _expect_auth_code(fn: Any, status_code: int) -> bool:
    try:
        fn()
    except AuthError as exc:
        return exc.status_code == status_code
    return False


def _run_in_dir(root: Path) -> dict[str, Any]:
    # ------------------------------------------------------------------
    # Judge 11A: Move 37 CFO X-Ray (Flat Allowance + Commercial Vendor Shadow Audit)
    # ------------------------------------------------------------------
    qdb_path: Path
    if REAL_CA_RATEBOOK.exists():
        qdb_path = REAL_CA_RATEBOOK
    else:
        qdb_path = root / "ca_temp.sqlite"
        ca_csv = root / "ca_temp.csv"
        ca_csv.write_text(
            "zip_code,carrier,vehicle_class,annual_premium,market_share_weight\n"
            "94107,Progressive,compact_suv,4754.70,0.50\n"
            "94107,CSAA,compact_suv,4754.70,0.50\n"
            "90012,Progressive,compact_suv,7025.08,0.50\n"
            "90012,CSAA,compact_suv,7025.08,0.50\n",
            encoding="utf-8",
        )
        from .openratebook.serff_compiler import parse_cdi_survey_csv
        from .openratebook.store import OpenRatebookStore

        OpenRatebookStore(qdb_path).upsert_cdi_survey_rows(parse_cdi_survey_csv(ca_csv), state="CA")

    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR, ratebook_db=qdb_path, apply_bls_insurance_cpi=True)

    flat_csv = (
        "employee_id,name,city,state,zip_code,hire_date,annual_miles,current_monthly_allowance,is_management,is_control_employee\n"
        "X01,Elena Rostova,San Francisco,CA,94107,2026-01-01,15000,950.00,false,false\n"
        "X02,David Morales,Los Angeles,CA,90012,2026-01-01,16000,950.00,false,false\n"
        "X03,Sarah Jenkins,Dallas,TX,75201,2026-01-01,18000,950.00,false,false\n"
        "X04,Liam OConnor,Austin,TX,78701,2026-01-01,14000,950.00,false,false\n"
        "X05,Priya Nair,Chicago,IL,60607,2026-01-01,15000,950.00,true,false\n"
        "X06,Kevin Wu,Seattle,WA,98101,2026-01-01,4200,950.00,false,false\n"
        "X07,Maya Brooks,Denver,CO,80202,2026-01-01,16500,950.00,false,false\n"
        "X08,Noah Reed,Columbus,OH,43215,2026-01-01,15500,950.00,false,false\n"
    )
    flat_xray = run_shadow_xray(flat_csv, mode="flat_allowance", store=store)

    vendor_csv = (
        "employee_id,name,city,state,zip_code,hire_date,annual_miles,vendor_monthly_fixed,vendor_variable_rate,vendor_saas_monthly\n"
        "X01,Elena Rostova,San Francisco,CA,94107,2026-01-01,15000,320.00,0.22,48.00\n"
        "X02,David Morales,Los Angeles,CA,90012,2026-01-01,16000,340.00,0.23,48.00\n"
        "X03,Sarah Jenkins,Dallas,TX,75201,2026-01-01,18000,450.00,0.28,48.00\n"
        "X04,Liam OConnor,Austin,TX,78701,2026-01-01,14000,450.00,0.28,48.00\n"
        "X05,Priya Nair,Chicago,IL,60607,2026-01-01,15000,470.00,0.30,48.00\n"
        "X06,Kevin Wu,Seattle,WA,98101,2026-01-01,4200,450.00,0.30,48.00\n"
        "X07,Maya Brooks,Denver,CO,80202,2026-01-01,16500,460.00,0.29,48.00\n"
        "X08,Noah Reed,Columbus,OH,43215,2026-01-01,15500,440.00,0.28,48.00\n"
    )
    hist_logs = (
        "trip_id,employee_id,trip_date,submitted_date,origin,destination,business_purpose,miles,classification\n"
        "HT-1,X01,2026-01-05,2026-04-20,SF Office,San Jose,Customer demo,85.0,business\n"
    )
    vendor_xray = run_shadow_xray(
        vendor_csv,
        mode="commercial_vendor",
        store=store,
        mileage_logs_csv=hist_logs,
        vendor_name="Opaque SaaS FAVR",
    )

    cutover_dir = root / "xray_cutover"
    cutover_res = export_xray_cutover_pack(vendor_xray, store=store, output_dir=cutover_dir, pii_encryption_enabled=True)
    brief_doc = pymupdf.open(cutover_res["board_switching_brief_pdf"])
    brief_text = "\n".join(p.get_text() for p in brief_doc)
    brief_pages = len(brief_doc)
    brief_doc.close()

    j11a_ok = (
        Decimal(flat_xray["summary"]["annual_employer_cash_savings"]) > Decimal("0.00")
        and Decimal(flat_xray["summary"]["current_employer_fica"]) > Decimal("0.00")
        and Decimal(flat_xray["summary"]["annual_employee_take_home_gain"]) > Decimal("0.00")
        and int(vendor_xray["summary"]["paga_red_flag_count"]) >= 2
        and int(vendor_xray["summary"]["irs_bomb_count"]) >= 2
        and Decimal(vendor_xray["summary"]["current_saas_fees"]) > Decimal("0.00")
        and brief_pages >= 1
        and "Opaque SaaS FAVR" in brief_text
        and "RED FLAG" in brief_text
        and cutover_res["transition_letter_count"] == 8
        and Path(cutover_res["cpa_prelaunch_signoff_binder_pdf"]).exists()
        and Path(cutover_res["program_yaml"]).exists()
        and Path(cutover_res["roster_csv"]).exists()
    )

    # ------------------------------------------------------------------
    # Judge 11B & 11C & 11D: Portal Encryption + Zero-Login Actions + Self-Healing + Prod Security
    # ------------------------------------------------------------------
    portal_db = root / "portal_move37.sqlite"
    pii_key = PiiVault.generate_key()
    vault = PiiVault(pii_key, key_id="k1")
    svc = FavrPortalService(portal_db, ratebook_db=qdb_path, pii_vault=vault)

    admin_pw = "SuperStrongCfo!2026"
    svc.auth.create_user("ADM", "cfo@enterprise.com", "admin", password=admin_pw)
    adm_tok, adm_principal = svc.auth.authenticate_password("cfo@enterprise.com", admin_pw)

    prog = FavrProgramConfig(
        program_name="Move37 Frictionless Program",
        tax_year=2026,
        standard_vehicle_id="toyota_rav4_le_2026",
        retention_years=4,
        projected_annual_business_miles=18000,  # 18k/20k = 0.90 -> capped at 0.75 IRS fixed pct! Triggers §2802 floor healing!
        projected_total_annual_miles=20000,
    )
    drivers = [
        Employee(
            employee_id=f"M{i:02d}",
            name=f"Unique Driver Name {i}",
            residence=Locality(city="San Francisco" if i == 1 else "Dallas", state="CA" if i == 1 else "TX", zip_code="94107" if i == 1 else "75201"),
            driving_territory=Locality(city="San Francisco" if i == 1 else "Dallas", state="CA" if i == 1 else "TX", zip_code="94107" if i == 1 else "75201"),
            hire_date=date(2026, 1, 1),
            projected_annual_business_miles=18000,
        )
        for i in range(1, 7)
    ]
    svc.setup_program_and_roster(adm_tok, "MAIN", prog, drivers)

    # Issue action links (no driver user login needed!)
    sent_emails: list[dict[str, str]] = []

    class _MockSmtpClient:
        def ehlo(self) -> None:
            return None

        def starttls(self) -> None:
            return None

        def login(self, u: str, p: str) -> None:
            return None

        def send_message(self, msg: Any) -> None:
            sent_emails.append({"to": str(msg["To"]), "subject": str(msg["Subject"]), "body": msg.get_content()})

        def quit(self) -> None:
            return None

    smtp_sender = SmtpEmailSender(
        SmtpConfig(host="smtp.mock.local", port=587, user="u", password="p", from_email="noreply@openfavr.local"),
        smtp_factory=lambda h, p: _MockSmtpClient(),
    )

    act_606 = svc.issue_driver_action_link(
        adm_tok,
        employee_id="M01",
        action_type="section_606_upload",
        driver_email="m01@enterprise.com",
        email_sender=smtp_sender,
    )
    act_email = svc.issue_driver_action_link(
        adm_tok,
        employee_id="M01",
        action_type="email_in_mileage",
    )

    vin_m01 = compute_vin_with_check_digit("1FA6P8CF0H5300011")
    dec_pdf = generate_sample_dec_page_pdf(
        None, "CSAA", "POL-M01-SECRET", "Unique Driver Name 1", vin_m01, date(2026, 1, 1), date(2026, 12, 31)
    )
    onb_action = svc.submit_section_606_via_action_token(
        action_token=act_606["action_token"],
        vin=vin_m01,
        make="Toyota",
        model="RAV4",
        model_year=2026,
        purchase_or_cap_cost=Decimal("31500.00"),
        odometer_reading=5000,
        dec_page_pdf_bytes=dec_pdf,
        signer_name="Unique Driver Name 1",
        submitted_date=date(2026, 1, 10),
        coverage_start_date=date(2026, 1, 1),
    )
    # Single-use replay blocked 401; wrong scope blocked 403
    action_replay_blocked_401 = _expect_auth_code(
        lambda: svc.submit_section_606_via_action_token(
            action_token=act_606["action_token"],
            vin=vin_m01,
            make="Toyota",
            model="RAV4",
            model_year=2026,
            purchase_or_cap_cost=Decimal("31500.00"),
            odometer_reading=5000,
            dec_page_pdf_bytes=dec_pdf,
            signer_name="Unique Driver Name 1",
        ),
        401,
    )
    action_wrong_scope_403 = _expect_auth_code(
        lambda: svc.submit_section_606_via_action_token(
            action_token=act_email["action_token"],
            vin=vin_m01,
            make="Toyota",
            model="RAV4",
            model_year=2026,
            purchase_or_cap_cost=Decimal("31500.00"),
            odometer_reading=5000,
            dec_page_pdf_bytes=dec_pdf,
            signer_name="Unique Driver Name 1",
        ),
        403,
    )

    # Onboard remaining 5 drivers normally (admin token) so plan meets >=5 compliant drivers
    for i in range(2, 7):
        vi = compute_vin_with_check_digit(f"1FA6P8CF0H530001{i}")
        dp = generate_sample_dec_page_pdf(
            None, "CSAA", f"POL-M0{i}", f"Unique Driver Name {i}", vi, date(2026, 1, 1), date(2026, 12, 31)
        )
        svc.driver_onboard_section_606(
            adm_tok, "MAIN", f"M0{i}", vi, "Toyota", "RAV4", 2026, Decimal("31500.00"), 5000, dp,
            f"Unique Driver Name {i}", submitted_date=date(2026, 1, 10), coverage_start_date=date(2026, 1, 1)
        )

    # Email-in MileIQ CSV attachment to miles+<token>@openfavr.local
    mileiq_csv = (
        "Start Date,End Date,Category,Miles,Start Location,End Location,Purpose\n"
        "2026-01-12,2026-01-12,Business,375.0,SF HQ,San Jose,Customer deployment\n"
        "2026-01-19,2026-01-19,Business,375.0,SF HQ,Oakland,Partner QBR\n"
    ).encode("utf-8")
    eml_bytes = build_sample_driver_email(
        to_addr=act_email["email_in_address"],
        from_addr="m01@enterprise.com",
        subject="January MileIQ Export",
        attachments=[("mileiq_jan.csv", "text/csv", mileiq_csv)],
    )
    email_ingest_res = svc.ingest_inbound_email(eml_bytes, as_of_date=date(2026, 1, 31))
    chain_ok, _ = svc.auth.verify_audit_chain()

    j11b_ok = (
        len(sent_emails) == 1
        and onb_action["compliant_on_submission"] is True
        and action_replay_blocked_401
        and action_wrong_scope_403
        and email_ingest_res["employee_id"] == "M01"
        and email_ingest_res["csv_results"][0]["valid_trip_count"] == 2
        and chain_ok
    )

    # Judge 11C: Self-Healing CA §2802 Monthly Close + Zero Plaintext in period_line_items
    close_res = svc.admin_close_month_and_export(
        adm_tok,
        program_id="MAIN",
        period_ym="2026-01",
        export_dir=root / "exports_healed",
        store_override=store,
        auto_heal_strict_state_floor=True,
    )
    line_items = svc.ledger.get_period_line_items("2026-01")
    w2_rows = svc.ledger.annual_w2_summary(2026)
    gl_res = export_gl_journal_csv(line_items, "2026-01", root / "gl_healed.csv")
    raw_sqlite_after_close = portal_db.read_bytes()
    no_driver_names_in_sqlite = all(
        f"Unique Driver Name {i}".encode("utf-8") not in raw_sqlite_after_close for i in range(1, 7)
    )
    hydrated_names_ok = any(r["employee_name"] == "Unique Driver Name 1" for r in line_items) and any(
        r["employee_name"] == "Unique Driver Name 1" for r in w2_rows
    )

    j11c_ok = (
        close_res["close"]["auto_healed_count"] == 1
        and Decimal(close_res["close"]["total_auto_healed_2802"]) > Decimal("0.00")
        and line_items[0]["compliant"] == 1
        and gl_res["balanced"] is True
        and no_driver_names_in_sqlite
        and hydrated_names_ok
    )

    # Judge 11D: Production Security Hardening & Mock Slack/SMTP Clocks Dispatch
    slack_posts: list[dict[str, Any]] = []
    slack_sender = SlackWebhookSender(
        "https://hooks.slack.com/services/T00/B00/XXX",
        http_post=lambda url, payload, t: slack_posts.append(payload) or type("R", (), {"status_code": 200, "raise_for_status": lambda s: None})(),
    )
    clk_report = evaluate_compliance_clocks(svc.ledger, "MAIN", date(2026, 2, 15), store)
    clk_dispatch = dispatch_alerts(
        clk_report,
        auth_store=svc.auth,
        actor_user_id=adm_principal.user_id,
        email_sender=smtp_sender,
        admin_emails=["cfo@enterprise.com"],
        slack_sender=slack_sender,
    )

    prev_prod = os.environ.get("OPENFAVR_PRODUCTION")
    prev_db = os.environ.get("OPENFAVR_PORTAL_DB")
    prev_limit = os.environ.get("OPENFAVR_AUTH_RATE_LIMIT")
    prev_pii = os.environ.get("OPENFAVR_PII_KEY")
    prev_dl = os.environ.get("OPENFAVR_DOWNLOAD_SECRET")
    try:
        os.environ["OPENFAVR_PRODUCTION"] = "1"
        os.environ["OPENFAVR_PORTAL_DB"] = str(portal_db)
        os.environ["OPENFAVR_AUTH_RATE_LIMIT"] = "2"
        os.environ["OPENFAVR_PII_KEY"] = PiiVault.generate_key()
        os.environ["OPENFAVR_DOWNLOAD_SECRET"] = "judge11-prod-download-signing-secret-32chars"
        auth_rate_limiter.reset()

        ml_prod_res = api_portal_magic_link(MagicLinkRequest(email="cfo@enterprise.com"), email_sender=smtp_sender)
        no_token_leaked = "magic_token" not in ml_prod_res and ml_prod_res.get("status") == "sent"

        api_portal_magic_link(MagicLinkRequest(email="cfo@enterprise.com"), email_sender=smtp_sender)
        rate_limited_429 = False
        try:
            api_portal_magic_link(MagicLinkRequest(email="cfo@enterprise.com"), email_sender=smtp_sender)
        except HTTPException as exc:
            rate_limited_429 = exc.status_code == 429

        path_override_blocked_403 = False
        try:
            api_portal_magic_link(MagicLinkRequest(email="cfo@enterprise.com", db_path=str(root / "evil.sqlite")))
        except HTTPException as exc:
            path_override_blocked_403 = exc.status_code == 403
    finally:
        auth_rate_limiter.reset()
        if prev_prod is None:
            os.environ.pop("OPENFAVR_PRODUCTION", None)
        else:
            os.environ["OPENFAVR_PRODUCTION"] = prev_prod
        if prev_db is None:
            os.environ.pop("OPENFAVR_PORTAL_DB", None)
        else:
            os.environ["OPENFAVR_PORTAL_DB"] = prev_db
        if prev_limit is None:
            os.environ.pop("OPENFAVR_AUTH_RATE_LIMIT", None)
        else:
            os.environ["OPENFAVR_AUTH_RATE_LIMIT"] = prev_limit
        if prev_pii is None:
            os.environ.pop("OPENFAVR_PII_KEY", None)
        else:
            os.environ["OPENFAVR_PII_KEY"] = prev_pii
        if prev_dl is None:
            os.environ.pop("OPENFAVR_DOWNLOAD_SECRET", None)
        else:
            os.environ["OPENFAVR_DOWNLOAD_SECRET"] = prev_dl

    revoked_ok = svc.auth.revoke_session(adm_tok)
    revoked_blocked_401 = _expect_auth_code(lambda: svc.auth.resolve_session(adm_tok), 401)

    j11d_ok = (
        len(slack_posts) == 1
        and len(clk_dispatch["deliveries"]) == 2
        and no_token_leaked
        and rate_limited_429
        and path_override_blocked_403
        and revoked_ok
        and revoked_blocked_401
    )

    # Judge 11E: Web Routes & Templates
    schema_paths = app.openapi()["paths"]
    routes_ok = all(
        p in schema_paths
        for p in (
            "/xray",
            "/action/{action_token}",
            "/api/xray/analyze",
            "/api/xray/brief-pdf",
            "/api/portal/auth/login",
            "/api/portal/auth/logout",
            "/api/portal/admin/action-link",
            "/api/portal/inbound-email",
            "/api/action/{action_token}/upload",
        )
    )
    xray_html = templates.get_template("xray.html").render()
    action_html = templates.get_template("action.html").render(action_token="tok-123")
    portal_html = templates.get_template("portal.html").render()
    j11e_ok = (
        routes_ok
        and "OpenFAVR X-Ray Audit" in xray_html
        and "OpenFAVR 1-Tap Driver Submission" in action_html
        and 'type="file" id="dPdfFile"' in portal_html
    )

    return {
        "judge_11a_move37_cfo_xray": {
            "passed": j11a_ok,
            "flat_savings_usd": flat_xray["summary"]["annual_employer_cash_savings"],
            "vendor_paga_flags": vendor_xray["summary"]["paga_red_flag_count"],
            "vendor_irs_bombs": vendor_xray["summary"]["irs_bomb_count"],
            "brief_pdf_pages": brief_pages,
            "transition_letters": cutover_res["transition_letter_count"],
        },
        "judge_11b_zero_login_driver_ops": {
            "passed": j11b_ok,
            "smtp_sent_count": len(sent_emails),
            "action_replay_blocked_401": action_replay_blocked_401,
            "action_wrong_scope_403": action_wrong_scope_403,
            "email_in_valid_trips": email_ingest_res["csv_results"][0]["valid_trip_count"],
        },
        "judge_11c_self_healing_2802_and_zero_name_leak": {
            "passed": j11c_ok,
            "auto_healed_count": close_res["close"]["auto_healed_count"],
            "total_auto_healed_2802": close_res["close"]["total_auto_healed_2802"],
            "no_driver_names_in_sqlite": no_driver_names_in_sqlite,
            "hydrated_names_ok": hydrated_names_ok,
        },
        "judge_11d_production_security_and_dispatch": {
            "passed": j11d_ok,
            "no_token_leaked": no_token_leaked,
            "rate_limited_429": rate_limited_429,
            "path_override_blocked_403": path_override_blocked_403,
            "session_revoked_401": revoked_blocked_401,
            "clock_deliveries": len(clk_dispatch["deliveries"]),
        },
        "judge_11e_web_routes_and_templates": {"passed": j11e_ok},
        "all_passed": j11a_ok and j11b_ok and j11c_ok and j11d_ok and j11e_ok,
    }

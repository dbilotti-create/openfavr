"""Outside Judge 15: Turnkey Self-Hosting Operability (Setup Wizard, Dossier, Signed URLs, Worker & S3)."""

from __future__ import annotations

import os
import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

from .auth import AuthError
from .crypto import PiiVault
from .dec_page_parser import compute_vin_with_check_digit, generate_sample_dec_page_pdf
from .driver_inbox import build_sample_driver_email
from .models import FavrProgramConfig
from .notify import SlackWebhookSender, SmtpConfig, SmtpEmailSender
from .portal import FavrPortalService
from .storage import DownloadSigner, LocalEncryptedBlobStore, S3CompatibleBlobStore
from .web import (
    ClosePreviewRequest,
    InviteUserRequest,
    SetupBootstrapRequest,
    api_portal_admin_close_preview,
    api_portal_admin_invite_user,
    api_portal_driver_dossier,
    api_portal_list_drivers,
    api_portal_setup,
    api_signed_download,
    app,
    templates,
)
from .worker import run_worker_cycle


REPO_ROOT = Path(__file__).resolve().parents[2]


def run_operability_judge(work_dir: Path | str | None = None) -> dict[str, Any]:
    """Run Outside Judge 15 verifying M1 + M2 end-to-end."""
    if work_dir is None:
        with tempfile.TemporaryDirectory(prefix="openfavr_ops_judge_") as tmp:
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
    # Judge 15A: First-Run Setup Wizard & Duplicate-Bootstrap Lockout
    # ------------------------------------------------------------------
    db_path = root / "operability_portal.sqlite"
    vault_key = PiiVault.generate_key()
    vault = PiiVault(vault_key, key_id="m1")
    svc = FavrPortalService(db_path, pii_vault=vault)

    needs_before = svc.auth.needs_setup()
    waiting_tick = run_worker_cycle(db_path=db_path, as_of_date=date(2026, 2, 1), pii_vault=vault)

    boot = svc.bootstrap_initial_admin_and_program(
        admin_email="cfo@acme-fleet.example",
        admin_password="CfoStrongPassword!2026",
        program_name="Acme Fleet Operations 2026",
        load_demo_fleet=True,
    )
    adm_tok = boot["session_token"]
    needs_after = svc.auth.needs_setup()
    dup_blocked_409 = _expect_auth_code(
        lambda: svc.bootstrap_initial_admin_and_program("other@co.com", "Password123!"),
        409,
    )

    j15a_ok = (
        needs_before is True
        and waiting_tick["status"] == "waiting_for_setup"
        and boot["employee_count"] == 10
        and needs_after is False
        and dup_blocked_409
    )

    # ------------------------------------------------------------------
    # Judge 15B: Employee Dossier, Signed Expiring Download URLs & Isolation
    # ------------------------------------------------------------------
    signer = DownloadSigner("judge15-signing-secret")
    inv_drv1 = svc.admin_invite_user(adm_tok, "emp1@acme-fleet.example", "driver", employee_id="EMP001", password="DriverPw!2026")
    drv1_tok, _ = svc.auth.authenticate_password("emp1@acme-fleet.example", "DriverPw!2026")
    svc.admin_invite_user(adm_tok, "emp2@acme-fleet.example", "driver", employee_id="EMP002", password="DriverPw!2026")
    drv2_tok, _ = svc.auth.authenticate_password("emp2@acme-fleet.example", "DriverPw!2026")

    vin1 = compute_vin_with_check_digit("1FA6P8CF0H5300201")
    pdf1 = generate_sample_dec_page_pdf(
        None, "CSAA", "POL-EMP001", "Elena Rostova", vin1, date(2026, 1, 1), date(2026, 12, 31)
    )
    onb1 = svc.driver_onboard_section_606(
        drv1_tok, "MAIN", "EMP001", vin1, "Toyota", "RAV4", 2026, Decimal("31500.00"), 1200,
        pdf1, "Elena Rostova", submitted_date=date(2026, 1, 10), coverage_start_date=date(2026, 1, 1),
    )

    dossier1 = svc.get_employee_dossier(adm_tok, "MAIN", "EMP001", signer=signer)
    cross_dossier_blocked_403 = _expect_auth_code(
        lambda: svc.get_employee_dossier(drv2_tok, "MAIN", "EMP001", signer=signer),
        403,
    )
    preview_url = dossier1["documents"][0]["preview_url"]
    sig_tok = preview_url.split("sig=")[1].split("&")[0]
    verified_kind, verified_rid = signer.verify(sig_tok)

    tamper_rejected = False
    try:
        signer.verify(sig_tok[:-4] + ("AAAA" if not sig_tok.endswith("AAAA") else "BBBB"))
    except ValueError:
        tamper_rejected = True

    expired_sig = signer.sign("document", onb1["document_id"], ttl_seconds=10, now_unix=1000)
    expired_rejected = False
    try:
        signer.verify(expired_sig, now_unix=1050)
    except ValueError:
        expired_rejected = True

    j15b_ok = (
        dossier1["employee"]["employee_id"] == "EMP001"
        and "content_bytes" not in dossier1["documents"][0]
        and verified_kind == "document"
        and verified_rid == onb1["document_id"]
        and cross_dossier_blocked_403
        and tamper_rejected
        and expired_rejected
    )

    # ------------------------------------------------------------------
    # Judge 15C: Guided Close Dry-Run Preview & Team Deactivation
    # ------------------------------------------------------------------
    inv_pay = svc.admin_invite_user(adm_tok, "pay@acme-fleet.example", "payroll", password="PayrollPw!2026")
    pay_tok, _ = svc.auth.authenticate_password("pay@acme-fleet.example", "PayrollPw!2026")

    # Onboard remaining drivers quickly so preview calculates compliant payouts
    for i in range(2, 11):
        eid = f"EMP{i:03d}"
        vi = compute_vin_with_check_digit(f"1FA6P8CF0H53002{i:02d}")
        dp = generate_sample_dec_page_pdf(None, "CSAA", f"POL-{eid}", eid, vi, date(2026, 1, 1), date(2026, 12, 31))
        svc.driver_onboard_section_606(
            adm_tok, "MAIN", eid, vi, "Toyota", "RAV4", 2026, Decimal("31500.00"), 1500,
            dp, eid, submitted_date=date(2026, 1, 10), coverage_start_date=date(2026, 1, 1),
        )

    preview = svc.preview_month_close(pay_tok, "MAIN", "2026-01", auto_heal_strict_state_floor=True)
    closes_still_empty = len(svc.ledger.list_period_closes()) == 0

    deact = svc.admin_deactivate_user(adm_tok, inv_pay["user"]["user_id"])
    deactivated_session_blocked_401 = _expect_auth_code(
        lambda: svc.preview_month_close(pay_tok, "MAIN", "2026-01"),
        401,
    )

    j15c_ok = (
        preview["step3_projected_close"]["dry_run"] is True
        and preview["step3_projected_close"]["total_employees"] == 10
        and Decimal(preview["step3_projected_close"]["total_tax_free"]) > Decimal("0.00")
        and closes_still_empty
        and deact["deactivated"] is True
        and deactivated_session_blocked_401
    )

    # ------------------------------------------------------------------
    # Judge 15D: Background Worker Tick & S3/R2 SigV4 Encrypted Blob Store
    # ------------------------------------------------------------------
    sent_emails: list[dict[str, str]] = []

    class _MockSmtp:
        def ehlo(self) -> None:
            return None

        def send_message(self, msg: Any) -> None:
            sent_emails.append({"to": str(msg["To"]), "subject": str(msg["Subject"])})

        def quit(self) -> None:
            return None

    smtp = SmtpEmailSender(
        SmtpConfig(host="mailpit", port=1025, from_email="noreply@openfavr.local", use_tls=False),
        smtp_factory=lambda h, p: _MockSmtp(),
    )
    slack_posts: list[dict[str, Any]] = []
    slack = SlackWebhookSender(
        "https://hooks.slack.com/services/T00/B00/WORK",
        http_post=lambda url, pl, t: slack_posts.append(pl) or type("R", (), {"status_code": 200, "raise_for_status": lambda s: None})(),
    )

    act_eml = svc.issue_driver_action_link(adm_tok, "EMP001", "email_in_mileage")
    eml_bytes = build_sample_driver_email(
        to_addr=act_eml["email_in_address"],
        from_addr="emp1@acme-fleet.example",
        subject="Worker Poll MileIQ",
        attachments=[
            (
                "jan.csv",
                "text/csv",
                b"Start Date,End Date,Category,Miles,Start Location,End Location,Purpose\n"
                b"2026-01-18,2026-01-18,Business,145.0,SF,Oakland,Account check-in\n",
            )
        ],
    )
    worker_res = run_worker_cycle(
        db_path=db_path,
        program_id="MAIN",
        as_of_date=date(2026, 7, 15),
        pii_vault=vault,
        email_sender=smtp,
        slack_sender=slack,
        imap_fetcher=lambda: [eml_bytes],
    )

    # Local + S3 SigV4 encrypted blob store round-trip
    local_blobs = LocalEncryptedBlobStore(root / "blobs", pii_vault=vault)
    local_blobs.put("docs/secret.pdf", pdf1)
    local_roundtrip = local_blobs.get("docs/secret.pdf") == pdf1

    s3_wire: dict[str, tuple[dict[str, str], bytes]] = {}

    def mock_s3_http(method: str, url: str, headers: dict[str, str], content: bytes) -> Any:
        if method == "PUT":
            s3_wire[url] = (headers, content)
            return type("Resp", (), {"content": b""})()
        hdrs, stored = s3_wire[url]
        return type("Resp", (), {"content": stored})()

    s3_store = S3CompatibleBlobStore(
        bucket="openfavr-vault",
        endpoint_url="https://r2.example.invalid",
        access_key="AKIAJudge15",
        secret_key="SecretJudge15",
        pii_vault=vault,
        http_client=mock_s3_http,
    )
    s3_store.put("EMP001/dec.pdf", pdf1)
    put_url = next(iter(s3_wire.keys()))
    put_hdrs, put_bytes = s3_wire[put_url]
    sigv4_ok = "AWS4-HMAC-SHA256" in put_hdrs["Authorization"] and b"%PDF-" not in put_bytes
    s3_roundtrip = s3_store.get("EMP001/dec.pdf") == pdf1

    j15d_ok = (
        worker_res["status"] == "ok"
        and worker_res["emails_ingested"] == 1
        and worker_res["deliveries_count"] >= 2
        and len(sent_emails) >= 1
        and len(slack_posts) == 1
        and local_roundtrip
        and sigv4_ok
        and s3_roundtrip
    )

    # ------------------------------------------------------------------
    # Judge 15E: Mailpit/Worker Compose, VERSION, render.yaml, Docs & Templates
    # ------------------------------------------------------------------
    compose_dev = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    version_txt = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
    render_cfg = yaml.safe_load((REPO_ROOT / "render.yaml").read_text(encoding="utf-8"))
    docs_ok = (REPO_ROOT / "docs" / "deployment.md").exists() and (REPO_ROOT / "docs" / "troubleshooting.md").exists()

    paths = app.openapi()["paths"]
    routes_ok = all(
        p in paths
        for p in (
            "/setup",
            "/login",
            "/portal/drivers/{employee_id}",
            "/api/portal/setup",
            "/api/portal/auth/cookie-login",
            "/api/portal/auth/cookie-exchange",
            "/api/portal/auth/cookie-logout",
            "/api/portal/auth/me",
            "/api/portal/admin/users",
            "/api/portal/admin/users/{user_id}/deactivate",
            "/api/portal/drivers",
            "/api/portal/drivers/{employee_id}/dossier",
            "/api/portal/admin/close-preview",
            "/api/downloads/signed",
        )
    )
    setup_html = templates.get_template("setup.html").render()
    login_html = templates.get_template("login.html").render()
    dossier_html = templates.get_template("dossier.html").render(employee_id="EMP001")
    portal_html = templates.get_template("portal.html").render()

    prev_secret = os.environ.get("OPENFAVR_DOWNLOAD_SECRET")
    prev_pii_key = os.environ.get("OPENFAVR_PII_KEY")
    prev_pii_kid = os.environ.get("OPENFAVR_PII_KEY_ID")
    os.environ["OPENFAVR_DOWNLOAD_SECRET"] = "judge15-signing-secret"
    os.environ["OPENFAVR_PII_KEY"] = vault_key
    os.environ["OPENFAVR_PII_KEY_ID"] = "m1"
    try:
        signed_web_resp = api_signed_download(sig=sig_tok, inline=1, db_path=str(db_path))
    finally:
        for k, prev in (
            ("OPENFAVR_DOWNLOAD_SECRET", prev_secret),
            ("OPENFAVR_PII_KEY", prev_pii_key),
            ("OPENFAVR_PII_KEY_ID", prev_pii_kid),
        ):
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev

    j15e_ok = (
        {"openfavr", "openfavr-worker", "mailpit"}.issubset(set(compose_dev.get("services", {}).keys()))
        and len(version_txt.split(".")) == 3
        and all(part.isdigit() for part in version_txt.split("."))
        and "services" in render_cfg
        and docs_ok
        and routes_ok
        and "First-Run Setup Wizard" in setup_html
        and "HttpOnly cookie sessions" in login_html
        and "Employee Compliance Dossier" in dossier_html
        and "Guided 5-Step Monthly Close Wizard" in portal_html
        and signed_web_resp.body.startswith(b"%PDF-")
    )

    return {
        "judge_15a_first_run_wizard": {
            "passed": j15a_ok,
            "bootstrapped_drivers": boot["employee_count"],
            "duplicate_setup_blocked_409": dup_blocked_409,
        },
        "judge_15b_dossier_and_signed_urls": {
            "passed": j15b_ok,
            "cross_driver_blocked_403": cross_dossier_blocked_403,
            "tamper_rejected": tamper_rejected,
            "expired_rejected": expired_rejected,
        },
        "judge_15c_close_preview_and_team": {
            "passed": j15c_ok,
            "preview_tax_free": preview["step3_projected_close"]["total_tax_free"],
            "closes_unmutated": closes_still_empty,
            "deactivated_401": deactivated_session_blocked_401,
        },
        "judge_15d_worker_and_s3_blob_store": {
            "passed": j15d_ok,
            "worker_emails_ingested": worker_res["emails_ingested"],
            "worker_deliveries": worker_res["deliveries_count"],
            "s3_sigv4_encrypted_roundtrip": sigv4_ok and s3_roundtrip,
        },
        "judge_15e_stack_docs_and_web_ui": {
            "passed": j15e_ok,
            "compose_services": sorted(compose_dev.get("services", {}).keys()),
            "signed_pdf_download_ok": signed_web_resp.body.startswith(b"%PDF-"),
        },
        "all_passed": j15a_ok and j15b_ok and j15c_ok and j15d_ok and j15e_ok,
    }

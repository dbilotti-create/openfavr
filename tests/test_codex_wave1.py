"""Wave 1 Release-Readiness Tests: Packaging, Security, Concurrency, Backup & Worker Safety."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import subprocess
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from email.message import EmailMessage
from pathlib import Path

import pytest

from openfavr.audit_pack import build_audit_pack
from openfavr.auth import AuthError, AuthStore
from openfavr.backup import create_verified_backup, restore_verified_backup
from openfavr.data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotStore
from openfavr.dec_page_parser import compute_vin_with_check_digit, generate_sample_dec_page_pdf
from openfavr.ledger import FavrLedger
from openfavr.mileage_validator import parse_mileage_csv
from openfavr.models import (
    Employee,
    FavrProgramConfig,
    Locality,
    MileageTrip,
    VehicleDeclaration,
)
from openfavr.paths import resolve_demo_dir, resolve_playbooks_dir, resolve_snapshot_dir
from openfavr.portal import FavrPortalService
from openfavr.storage import DownloadSigner
from openfavr.web import (
    ValidateLogsRequest,
    XrayAnalyzeRequest,
    api_validate_logs,
    api_xray_analyze,
)
from openfavr.worker import process_imap_mailbox, run_worker_cycle

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_packaging_paths_and_wheel_contents(tmp_path: Path) -> None:
    """#25: Path resolvers work and built wheel contains HTML templates and share data."""
    assert (resolve_snapshot_dir() / "manifest.json").exists()
    assert (resolve_demo_dir() / "program.yaml").exists()
    assert resolve_playbooks_dir().exists()

    wheel_dir = tmp_path / "wheelhouse"
    wheel_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--no-build-isolation",
            "--wheel-dir",
            str(wheel_dir),
            str(REPO_ROOT),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    wheels = list(wheel_dir.glob("openfavr-*.whl"))
    assert len(wheels) == 1, f"Expected 1 built wheel, got {wheels}\n{proc.stdout}\n{proc.stderr}"

    with zipfile.ZipFile(wheels[0]) as zf:
        names = set(zf.namelist())

    for tpl in ("index.html", "portal.html", "setup.html", "login.html", "dossier.html", "xray.html"):
        assert f"openfavr/templates/{tpl}" in names, f"Missing template {tpl} in wheel"

    assert any(n.endswith("share/openfavr/data/snapshots/2026-q4/manifest.json") for n in names)
    assert any(n.endswith("share/openfavr/examples/demo_fleet/program.yaml") for n in names)
    assert any(n.endswith("share/openfavr/playbooks/irs_audit_response_checklist.md") for n in names)
    assert any(n.endswith("share/openfavr/playbooks/ca_strict_2802_fleet.yaml") for n in names)


def test_production_secrets_and_compose_hardening(monkeypatch: pytest.MonkeyPatch) -> None:
    """#21, #30: DownloadSigner fails closed in production and Compose/env defaults are safe."""
    monkeypatch.setenv("OPENFAVR_PRODUCTION", "1")
    monkeypatch.delenv("OPENFAVR_DOWNLOAD_SECRET", raising=False)
    with pytest.raises(RuntimeError, match="OPENFAVR_DOWNLOAD_SECRET"):
        DownloadSigner.from_env()

    monkeypatch.setenv("OPENFAVR_DOWNLOAD_SECRET", "short")
    with pytest.raises(RuntimeError, match="32 characters"):
        DownloadSigner.from_env()

    monkeypatch.setenv("OPENFAVR_DOWNLOAD_SECRET", "super-secret-prod-key-0123456789abcdef")
    signer = DownloadSigner.from_env()
    tok = signer.sign("document", "doc-1")
    assert signer.verify(tok) == ("document", "doc-1")

    compose_text = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "${OPENFAVR_DOWNLOAD_SECRET:?Set OPENFAVR_DOWNLOAD_SECRET in .env}" in compose_text
    assert "${OPENFAVR_PII_KEY:?Set OPENFAVR_PII_KEY in .env}" in compose_text
    assert "127.0.0.1:8025:8025" in compose_text
    assert "127.0.0.1:1025:1025" in compose_text

    env_text = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "OPENFAVR_SMTP_HOST=mailpit" in env_text
    assert "OPENFAVR_SMTP_PORT=1025" in env_text
    assert "OPENFAVR_SMTP_USE_TLS=false" in env_text


def test_templates_no_interpolated_innerhtml() -> None:
    """#22: HTML templates avoid unsafe interpolated innerHTML assignments."""
    tpl_dir = REPO_ROOT / "src" / "openfavr" / "templates"
    unsafe_pattern = re.compile(r"\.innerHTML\s*=\s*`[^`]*\$\{", re.DOTALL)
    for html_file in sorted(tpl_dir.glob("*.html")):
        src = html_file.read_text(encoding="utf-8")
        assert not unsafe_pattern.search(src), f"Unsafe innerHTML interpolation found in {html_file.name}"


def test_web_path_traversal_and_audit_pack_bounds(tmp_path: Path) -> None:
    """#23: Web CSV endpoints cannot read local disk paths and audit_pack blocks traversal IDs."""
    secret_target = str(REPO_ROOT / "pyproject.toml")

    assert parse_mileage_csv(secret_target, default_employee_id="EMP001", allow_file_path=False) == []

    logs_res = api_validate_logs(ValidateLogsRequest(csv_text=secret_target))
    assert logs_res["valid_trip_count"] == 0

    with pytest.raises(ValueError):
        api_xray_analyze(XrayAnalyzeRequest(mode="flat_allowance", csv_text=secret_target))

    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    prog = FavrProgramConfig(program_name="Bounds Test", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    bad_emp = Employee(
        employee_id="../../escape",
        name="Malicious",
        residence=Locality(city="San Francisco", state="CA", zip_code="94107"),
        driving_territory=Locality(city="San Francisco", state="CA", zip_code="94107"),
        hire_date=date(2026, 1, 1),
    )
    decl = VehicleDeclaration(
        employee_id="../../escape",
        declaration_date=date(2026, 1, 1),
        submitted_date=date(2026, 1, 1),
        coverage_start_date=date(2026, 1, 1),
        declaration_type="initial",
        make="Toyota",
        model="RAV4",
        model_year=2026,
        purchase_or_cap_cost=Decimal("31500.00"),
        vin=compute_vin_with_check_digit("JTMW1RFV0TD000001"),
        insurance_limits_verified=True,
        insurance_limits_str="100/300/50",
        policy_expiration_date=date(2026, 12, 31),
        odometer_reading=1200,
        no_prohibited_depreciation_attested=True,
    )
    trip = MileageTrip(
        trip_id="T1",
        employee_id="../../escape",
        trip_date=date(2026, 1, 5),
        submitted_date=date(2026, 1, 6),
        origin="SF",
        destination="SJ",
        business_purpose="Test",
        miles=Decimal("25"),
    )
    with pytest.raises(ValueError, match="Unsafe employee_id"):
        build_audit_pack(prog, [bad_emp], [decl], [trip], store, tmp_path / "pack")


def _admin_token(svc: FavrPortalService, email: str = "admin@test.com") -> str:
    ml = svc.auth.issue_magic_link(email)
    tok, _ = svc.auth.exchange_magic_link(ml)
    return tok


def test_action_token_retry_and_email_scope_enforcement(tmp_path: Path) -> None:
    """#24: Single-use action tokens stay valid after failed validation and email enforces scope."""
    db_file = tmp_path / "portal_tokens.sqlite"
    svc = FavrPortalService(db_file)
    svc.auth.create_user("ADM", "admin@test.com", "admin")
    adm_tok = _admin_token(svc)
    svc.setup_program_and_roster(
        adm_tok,
        "MAIN",
        FavrProgramConfig(program_name="Token Test", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026"),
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

    sec606_link = svc.issue_driver_action_link(adm_tok, "E1", "section_606_upload")
    tok_606 = sec606_link["action_token"]

    # Invalid PDF fails BEFORE consuming token
    with pytest.raises(Exception):
        svc.submit_section_606_via_action_token(
            tok_606,
            vin=compute_vin_with_check_digit("JTMW1RFV0TD000001"),
            make="Toyota",
            model="RAV4",
            model_year=2026,
            purchase_or_cap_cost=Decimal("31500.00"),
            odometer_reading=1200,
            dec_page_pdf_bytes=b"NOT_A_PDF",
            signer_name="Driver One",
        )

    # Valid retry with same single-use token succeeds, then is consumed
    good_pdf = generate_sample_dec_page_pdf(
        output_path=None,
        carrier="GEICO",
        policy_number="POL-100",
        named_insured="Driver One",
        vin=compute_vin_with_check_digit("JTMW1RFV0TD000001"),
        effective_date=date(2026, 1, 1),
        expiration_date=date(2026, 12, 31),
    )
    ok_res = svc.submit_section_606_via_action_token(
        tok_606,
        vin=compute_vin_with_check_digit("JTMW1RFV0TD000001"),
        make="Toyota",
        model="RAV4",
        model_year=2026,
        purchase_or_cap_cost=Decimal("31500.00"),
        odometer_reading=1200,
        dec_page_pdf_bytes=good_pdf,
        signer_name="Driver One",
    )
    assert ok_res["employee_id"] == "E1"

    with pytest.raises(AuthError):
        svc.submit_section_606_via_action_token(
            tok_606,
            vin=compute_vin_with_check_digit("JTMW1RFV0TD000001"),
            make="Toyota",
            model="RAV4",
            model_year=2026,
            purchase_or_cap_cost=Decimal("31500.00"),
            odometer_reading=1200,
            dec_page_pdf_bytes=good_pdf,
            signer_name="Driver One",
        )

    # Email-in mileage token rejects PDF attachment with 403
    mile_link = svc.issue_driver_action_link(adm_tok, "E1", "email_in_mileage")
    msg = EmailMessage()
    msg["From"] = "driver@test.com"
    msg["To"] = mile_link["email_in_address"]
    msg["Subject"] = "Wrong attachment type"
    msg.set_content("Attached dec page")
    msg.add_attachment(good_pdf, maintype="application", subtype="pdf", filename="dec.pdf")

    with pytest.raises(AuthError) as exc_info:
        svc.ingest_inbound_email(msg.as_bytes())
    assert exc_info.value.status_code == 403


def test_backup_tamper_does_not_overwrite_target(tmp_path: Path) -> None:
    """#27: Corrupted/tampered backup aborts staged restore and preserves existing target DB."""
    src_db = tmp_path / "src.sqlite"
    auth = AuthStore(src_db)
    auth.create_user("ADM", "admin@test.com", "admin")
    auth.append_audit_event("ADM", "admin", "SETUP", "MAIN", {"ok": True})

    bdir = tmp_path / "backup"
    meta = create_verified_backup(src_db, bdir)
    assert meta["audit_chain_intact"] is True
    assert meta["audit_event_count"] == 2

    target_db = tmp_path / "live_target.sqlite"
    target_auth = AuthStore(target_db)
    target_auth.create_user("LIVE", "live@test.com", "admin")
    before_sha = hashlib.sha256(target_db.read_bytes()).hexdigest()

    # Corrupt a byte inside the plaintext backup copy
    bak_file = bdir / "openfavr_backup_plain.sqlite"
    raw = bytearray(bak_file.read_bytes())
    raw[-1] ^= 0xFF
    bak_file.write_bytes(bytes(raw))

    with pytest.raises(RuntimeError):
        restore_verified_backup(bdir, target_db)

    assert hashlib.sha256(target_db.read_bytes()).hexdigest() == before_sha


def test_worker_fault_isolation_and_imap_uid_tracking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#28: Worker isolates bad emails and uses IMAP BODY.PEEK[] + UID tracking."""
    db_file = tmp_path / "worker.sqlite"
    svc = FavrPortalService(db_file)
    svc.auth.create_user("ADM", "admin@test.com", "admin")
    adm_tok = _admin_token(svc)
    svc.setup_program_and_roster(
        adm_tok,
        "MAIN",
        FavrProgramConfig(program_name="Worker Test", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026"),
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
    mile_tok = svc.issue_driver_action_link(adm_tok, "E1", "email_in_mileage")["action_token"]

    good_msg = EmailMessage()
    good_msg["From"] = "d1@test.com"
    good_msg["To"] = f"miles+{mile_tok}@openfavr.local"
    good_msg["Subject"] = "Jan trips"
    good_msg.set_content("See attached CSV")
    good_msg.add_attachment(
        b"trip_date,origin,destination,purpose,miles,category\n2026-01-10,SF,SJ,Customer,35.0,Business\n",
        maintype="text",
        subtype="csv",
        filename="mileiq.csv",
    )

    bad_msg = EmailMessage()
    bad_msg["From"] = "stranger@test.com"
    bad_msg["To"] = "miles+missing@openfavr.local"
    bad_msg["Subject"] = "Bad token"
    bad_msg.set_content("No valid token")

    cycle = run_worker_cycle(
        db_file,
        program_id="MAIN",
        as_of_date=date(2026, 1, 15),
        imap_fetcher=lambda: [bad_msg.as_bytes(), good_msg.as_bytes()],
    )
    assert cycle["emails_ingested"] == 1
    assert cycle["emails_failed"] == 1
    assert len(cycle["failed_details"]) == 1

    # Stateful fake IMAP testing BODY.PEEK[] and UID replay guard
    class FakeImap:
        def __init__(self, payloads: dict[bytes, bytes]) -> None:
            self.payloads = payloads
            self.fetch_args: list[str] = []
            self.stored_seen: list[bytes] = []

        def login(self, user: str, pwd: str) -> tuple[str, list[bytes]]:
            return ("OK", [b"logged in"])

        def select(self, folder: str) -> tuple[str, list[bytes]]:
            return ("OK", [b"2"])

        def logout(self) -> tuple[str, list[bytes]]:
            return ("BYE", [b"bye"])

        def uid(self, cmd: str, *args: object) -> tuple[str, list[object]]:
            upper = cmd.upper()
            if upper == "SEARCH":
                unseen = [u for u in self.payloads if u not in self.stored_seen]
                return ("OK", [b" ".join(unseen)])
            if upper == "FETCH":
                u = args[0] if isinstance(args[0], bytes) else str(args[0]).encode("ascii")
                spec = str(args[1])
                self.fetch_args.append(spec)
                return ("OK", [(b"1 (BODY[] {0})", self.payloads[u])])
            if upper == "STORE":
                u = args[0] if isinstance(args[0], bytes) else str(args[0]).encode("ascii")
                self.stored_seen.append(u)
                return ("OK", [b"1"])
            return ("NO", [])

    good_msg2 = EmailMessage()
    good_msg2["From"] = "d1@test.com"
    good_msg2["To"] = f"miles+{mile_tok}@openfavr.local"
    good_msg2["Subject"] = "Jan trips 2"
    good_msg2.set_content("See attached CSV")
    good_msg2.add_attachment(
        b"trip_date,origin,destination,purpose,miles,category\n2026-01-11,SF,OAK,Customer,18.0,Business\n",
        maintype="text",
        subtype="csv",
        filename="mileiq2.csv",
    )

    monkeypatch.setenv("OPENFAVR_IMAP_HOST", "imap.test.local")
    monkeypatch.setenv("OPENFAVR_IMAP_USER", "ingest@test.local")
    monkeypatch.setenv("OPENFAVR_IMAP_PASSWORD", "secret")

    fake = FakeImap({b"42": good_msg2.as_bytes(), b"43": bad_msg.as_bytes()})
    ing1, fail1 = process_imap_mailbox(svc, date(2026, 1, 15), imap_client_factory=lambda h, p: fake)
    assert all(spec == "(BODY.PEEK[])" for spec in fake.fetch_args)
    assert len(ing1) == 1
    assert len(fail1) == 1
    assert fake.stored_seen == [b"42"]

    # Second run skips already-ingested UID 42 even if unread, while retrying failed UID 43
    fake.stored_seen.clear()
    fake.fetch_args.clear()
    ing2, fail2 = process_imap_mailbox(svc, date(2026, 1, 15), imap_client_factory=lambda h, p: fake)
    assert len(fake.fetch_args) == 1
    assert ing2 == []
    assert len(fail2) == 1


def test_sqlite_wal_fk_and_concurrent_audit_chain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#32, #35: Opt-in WAL + FK pragmas work and 16-thread audit appends stay serialized."""
    monkeypatch.setenv("OPENFAVR_SQLITE_WAL", "1")
    db_file = tmp_path / "concurrent.sqlite"

    ledger = FavrLedger(db_file)
    auth = AuthStore(db_file)

    with ledger._connect() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1

    with auth._connect() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1

    def _append(i: int) -> None:
        AuthStore(db_file).append_audit_event(f"U{i}", "admin", "PING", f"T{i}", {"seq": i})

    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(_append, range(16)))

    assert auth.verify_audit_chain() == (True, 16)

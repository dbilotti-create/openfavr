"""Outside Judge 24 & Rung 3 (v1.0.0) tests: RFC 6962 Merkle proofs, RFC 3161 TSA, zero-DB verifier, & Tamper Lab."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from openfavr.cli import main as cli_main
from openfavr.data_loader import DEFAULT_SNAPSHOT_DIR
from openfavr.dec_page_parser import compute_vin_with_check_digit, generate_sample_dec_page_pdf
from openfavr.judge_24_tamper_lab import run_judge_24_offline_verifier_tamper_lab
from openfavr.merkle_tsa import (
    LocalTsaAuthority,
    build_merkle_tree,
    request_rfc3161_timestamp,
    verify_merkle_inclusion_proof,
    verify_rfc3161_response,
)
from openfavr.models import Employee, FavrProgramConfig, Locality
from openfavr.offline_verifier import export_self_proving_bundle, verify_self_proving_bundle
from openfavr.portal import FavrPortalService
from openfavr.web import app
from openfavr.worker import run_worker_cycle


def test_judge_24_offline_verifier_and_adversarial_tamper_lab(tmp_path: Path) -> None:
    """Outside Judge 24: authentic anchored bundle passes 100%; all 7 bit-flip/cheat attacks detected 100%."""
    res = run_judge_24_offline_verifier_tamper_lab(work_dir=tmp_path)
    assert res["all_passed"] is True, res
    assert res["clean_verification"]["verified"] is True
    assert res["clean_verification"]["w2_penny_drift"] == "0.00"
    assert res["clean_verification"]["snapshot_verified"] is True
    assert res["all_tamper_detected"] is True
    assert len(res["tamper_scenarios"]) == 7
    for name, outcome in res["tamper_scenarios"].items():
        assert outcome["detected"] is True, f"Tamper {name} escaped detection: {outcome}"


def test_rfc3161_http_transport_and_merkle_inclusion_proofs() -> None:
    """Rung 3 Step 2.1: Merkle trees (1, 2, 5, 17 leaves) and HTTP application/timestamp-query RFC 3161 round-trip."""
    for count in (1, 2, 5, 17):
        leaves = [(f"leaf_{i:02d}", f"payload-{i}".encode("utf-8")) for i in range(count)]
        tree = build_merkle_tree(leaves)
        assert tree["leaf_count"] == count
        for key, raw in leaves:
            proof = tree["proofs_by_key"][key]
            assert verify_merkle_inclusion_proof(raw, proof, tree["root_hex"]) is True
            assert verify_merkle_inclusion_proof(raw + b"x", proof, tree["root_hex"]) is False

    tsa = LocalTsaAuthority.generate("HTTP Mock TSA")
    digest_hex = hashlib.sha256(b"merkle-root-test").hexdigest()

    def _tsa_handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["Content-Type"] == "application/timestamp-query"
        tsr = tsa.issue_timestamp_response(req.content)
        return httpx.Response(200, content=tsr, headers={"Content-Type": "application/timestamp-reply"})

    res = request_rfc3161_timestamp(
        digest_hex,
        tsa_url="https://tsa.example.test/tsr",
        transport=httpx.MockTransport(_tsa_handler),
    )
    assert res["verified"] is True
    assert res["merkle_root_sha256"] == digest_hex
    assert res["tsa_provider"] == "https://tsa.example.test/tsr"

    import base64

    wrong_digest = hashlib.sha256(b"wrong-root").hexdigest()
    with pytest.raises(ValueError, match="imprint"):
        verify_rfc3161_response(
            base64.b64decode(res["tsr_b64"]),
            wrong_digest,
            trusted_tsa_cert_pem=tsa.cert_pem,
        )


def test_cli_verify_bundle_worker_tsa_and_web_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rung 3 Step 2.4: CLI `openfavr verify-bundle`, `audit judge-24`, worker TSA hook, & auditor endpoints."""
    db_file = tmp_path / "rung3.sqlite"
    monkeypatch.setenv("OPENFAVR_PRODUCTION", "0")
    monkeypatch.setenv("OPENFAVR_PORTAL_DB", str(db_file))
    svc = FavrPortalService(db_file)
    svc.auth.create_user("ADM", "adm@test.com", "admin")
    ml = svc.auth.issue_magic_link("adm@test.com")
    raw_tok, _ = svc.auth.exchange_magic_link(ml)
    tok = f"Bearer {raw_tok}"

    prog = FavrProgramConfig(program_name="Rung3 Plan", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    emps = [
        Employee(
            employee_id=f"R3_E{i}",
            name=f"Driver R3_{i}",
            residence=Locality(city="Dallas", state="TX", zip_code="75201"),
            driving_territory=Locality(city="Dallas", state="TX", zip_code="75201"),
            hire_date=date(2025, 1, 1),
        )
        for i in range(1, 6)
    ]
    svc.setup_program_and_roster(tok, "MAIN", prog, emps)
    for idx, emp in enumerate(emps):
        vin = compute_vin_with_check_digit(f"1FA6P8CF0R5{idx + 60:06d}")
        pdf = generate_sample_dec_page_pdf(
            tmp_path / f"{emp.employee_id}.pdf",
            carrier="Progressive",
            policy_number=f"POL-R3-{idx}",
            named_insured=emp.name,
            vin=vin,
            effective_date=date(2026, 1, 1),
            expiration_date=date(2026, 12, 31),
            annual_premium=Decimal("1800.00"),
        )
        svc.driver_onboard_section_606(
            tok,
            program_id="MAIN",
            employee_id=emp.employee_id,
            vin=vin,
            make="Toyota",
            model="RAV4",
            model_year=2025,
            purchase_or_cap_cost=Decimal("31500.00"),
            cost_as_new=Decimal("33900.00"),
            odometer_reading=10000,
            dec_page_pdf_bytes=pdf,
            signer_name=emp.name,
            submitted_date=date(2026, 1, 5),
            coverage_start_date=date(2026, 1, 1),
        )
        svc.driver_log_single_trip(
            tok,
            program_id="MAIN",
            employee_id=emp.employee_id,
            trip_date=date(2026, 1, 15),
            origin="HQ",
            destination="Client",
            business_purpose="Audit visit",
            miles=Decimal("450.00"),
            submitted_date=date(2026, 1, 16),
        )

    svc.admin_close_month_and_export(tok, "MAIN", "2026-01", export_dir=tmp_path / "exports")

    # Worker automatic TSA anchor hook
    w_res = run_worker_cycle(
        db_path=db_file,
        as_of_date=date(2026, 1, 31),
        enable_tsa_anchoring=True,
        bundle_out_dir=tmp_path / "worker_bundle",
    )
    assert w_res["tsa_anchor"] is not None
    assert w_res["tsa_anchor"]["rfc3161_anchor"]["verified"] is True

    w_bundle_dir = Path(w_res["tsa_anchor"]["bundle_dir"])
    runner = CliRunner()
    r_ok = runner.invoke(
        cli_main,
        [
            "verify-bundle",
            str(w_bundle_dir),
            "--tsa-cert",
            str(w_bundle_dir / "tsa_cert.pem"),
            "--snapshot-dir",
            str(DEFAULT_SNAPSHOT_DIR),
        ],
    )
    assert r_ok.exit_code == 0, r_ok.output
    assert json.loads(r_ok.output)["verified"] is True

    # Tamper 1 byte -> verify-bundle exits 1
    p_close = w_bundle_dir / "period_closes.json"
    p_close.write_text(p_close.read_text(encoding="utf-8") + " ", encoding="utf-8")
    r_bad = runner.invoke(cli_main, ["verify-bundle", str(w_bundle_dir)])
    assert r_bad.exit_code == 1
    assert json.loads(r_bad.output)["verified"] is False

    # FastAPI endpoints for self-proving bundle & anchor listing
    client = TestClient(app)
    r_bundle = client.post(
        "/api/portal/auditor/self-proving-bundle",
        headers={"Authorization": tok},
        json={"program_id": "MAIN", "tax_year": 2026, "output_dir": str(tmp_path / "api_bundle")},
    )
    assert r_bundle.status_code == 200
    assert r_bundle.json()["rfc3161_anchor"]["verified"] is True

    r_anchors = client.get("/api/portal/auditor/anchors?tax_year=2026", headers={"Authorization": tok})
    assert r_anchors.status_code == 200
    assert r_anchors.json()["count"] >= 2

    # verify offline clean on API bundle too
    assert verify_self_proving_bundle(Path(r_bundle.json()["bundle_dir"]))["verified"] is True

    # Portal Rung 3 UI controls present
    r_portal = client.get("/portal")
    assert r_portal.status_code == 200
    for marker in ('id="tsaUrl"', 'id="btnSelfProvingBundle"', 'id="btnListAnchors"'):
        assert marker in r_portal.text

    # CLI Judge 24
    r_j24 = runner.invoke(cli_main, ["audit", "judge-24"])
    assert r_j24.exit_code == 0, r_j24.output
    assert json.loads(r_j24.output)["all_passed"] is True

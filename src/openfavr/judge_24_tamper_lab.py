"""Outside Judge 24: Zero-DB Offline Verifier & Adversarial RFC 3161 / Merkle Tamper Lab."""

from __future__ import annotations

import json
import shutil
import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from .data_loader import DEFAULT_SNAPSHOT_DIR
from .dec_page_parser import compute_vin_with_check_digit, generate_sample_dec_page_pdf
from .merkle_tsa import LocalTsaAuthority
from .models import Employee, FavrProgramConfig, Locality
from .offline_verifier import export_self_proving_bundle, verify_self_proving_bundle
from .portal import FavrPortalService


def _flip_middle_byte(path: Path) -> None:
    raw = bytearray(path.read_bytes())
    assert len(raw) > 8, f"File too small to flip byte: {path}"
    idx = len(raw) // 2
    raw[idx] ^= 0x01
    path.write_bytes(bytes(raw))


def run_judge_24_offline_verifier_tamper_lab(work_dir: Path | str | None = None) -> dict[str, Any]:
    """Build a closed payroll bundle with RFC 3161 TSA anchor, verify clean, then assert 100% tamper detection."""
    if work_dir is not None:
        root = Path(work_dir)
        root.mkdir(parents=True, exist_ok=True)
        return _execute_lab(root)
    with tempfile.TemporaryDirectory(prefix="openfavr_judge24_") as tmp:
        return _execute_lab(Path(tmp))


def _execute_lab(root: Path) -> dict[str, Any]:
    svc = FavrPortalService(root / "judge24.sqlite")
    svc.auth.create_user("ADM", "adm@enterprise.test", "admin")
    ml = svc.auth.issue_magic_link("adm@enterprise.test")
    raw_tok, _ = svc.auth.exchange_magic_link(ml)
    tok = f"Bearer {raw_tok}"

    prog = FavrProgramConfig(program_name="Judge 24 Rung 3 Fleet", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    emps = [
        Employee(
            employee_id=f"J24_E{i}",
            name=f"Driver J24_{i}",
            residence=Locality(city="Dallas", state="TX", zip_code="75201"),
            driving_territory=Locality(city="Dallas", state="TX", zip_code="75201"),
            hire_date=date(2025, 1, 1),
        )
        for i in range(1, 6)
    ]
    svc.setup_program_and_roster(tok, "MAIN", prog, emps)
    dec_dir = root / "decs"
    for idx, emp in enumerate(emps):
        vin = compute_vin_with_check_digit(f"1FA6P8CF0R5{idx + 80:06d}")
        pdf = generate_sample_dec_page_pdf(
            dec_dir / f"{emp.employee_id}.pdf",
            carrier="Progressive",
            policy_number=f"POL-J24-{idx}",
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
        for mo in (1, 2):
            svc.driver_log_single_trip(
                tok,
                program_id="MAIN",
                employee_id=emp.employee_id,
                trip_date=date(2026, mo, 15),
                origin="HQ",
                destination="Client Site",
                business_purpose="Enterprise field audit",
                miles=Decimal("450.00"),
                submitted_date=date(2026, mo, 16),
            )

    exports_dir = root / "exports"
    svc.admin_close_month_and_export(tok, "MAIN", "2026-01", export_dir=exports_dir)
    svc.admin_close_month_and_export(tok, "MAIN", "2026-02", export_dir=exports_dir)

    tsa = LocalTsaAuthority.generate("Judge 24 Trusted TSA")
    bundle_root = root / "self_proving_bundle"
    anchored = export_self_proving_bundle(
        svc,
        tok,
        program_id="MAIN",
        tax_year=2026,
        output_dir=bundle_root,
        local_tsa=tsa,
    )
    bundle_dir = Path(anchored["bundle_dir"])

    clean = verify_self_proving_bundle(
        bundle_dir,
        trusted_tsa_cert_pem=tsa.cert_pem,
        snapshot_dir=DEFAULT_SNAPSHOT_DIR,
    )

    # 7 Adversarial Single-Bit / Payload Tamper Drills on Isolated Copies
    tamper_results: dict[str, dict[str, Any]] = {}

    def _run_tamper(name: str, mutator: Any, *, override_trust: str | None = None) -> None:
        copy_dir = root / f"tamper_{name}"
        if copy_dir.exists():
            shutil.rmtree(copy_dir)
        shutil.copytree(bundle_dir, copy_dir)
        mutator(copy_dir)
        res = verify_self_proving_bundle(
            copy_dir,
            trusted_tsa_cert_pem=override_trust if override_trust is not None else tsa.cert_pem,
            snapshot_dir=DEFAULT_SNAPSHOT_DIR,
        )
        tamper_results[name] = {
            "detected": not res["verified"],
            "errors": res["errors"],
        }

    _run_tamper(
        "pdf_bitflip",
        lambda d: _flip_middle_byte(next((d / "artifacts").glob("*.pdf"))),
    )
    _run_tamper(
        "gusto_csv_bitflip",
        lambda d: _flip_middle_byte(next((d / "artifacts").glob("*gusto*.csv"))),
    )

    def _tamper_w2_one_cent(d: Path) -> None:
        p = d / "w2_summary.json"
        w2 = json.loads(p.read_text(encoding="utf-8"))
        w2[0]["annual_nontaxable_reimbursement"] = str(Decimal(w2[0]["annual_nontaxable_reimbursement"]) + Decimal("0.01"))
        p.write_text(json.dumps(w2, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    _run_tamper("w2_one_cent_cheat", _tamper_w2_one_cent)

    def _tamper_audit_row(d: Path) -> None:
        p = d / "audit_events.json"
        evs = json.loads(p.read_text(encoding="utf-8"))
        evs[-1]["action"] = "tampered_action"
        p.write_text(json.dumps(evs, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    _run_tamper("audit_event_payload", _tamper_audit_row)

    def _tamper_merkle_sibling(d: Path) -> None:
        p = d / "merkle_proof.json"
        mk = json.loads(p.read_text(encoding="utf-8"))
        first_key = sorted(mk["proofs_by_key"])[0]
        h = mk["proofs_by_key"][first_key][0]["hash"]
        flipped = ("0" if h[0] != "0" else "1") + h[1:]
        mk["proofs_by_key"][first_key][0]["hash"] = flipped
        p.write_text(json.dumps(mk, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    _run_tamper("merkle_proof_sibling", _tamper_merkle_sibling)
    _run_tamper("rfc3161_tsr_bitflip", lambda d: _flip_middle_byte(d / "anchor.tsr"))

    rogue_tsa = LocalTsaAuthority.generate("Rogue Evil TSA")
    _run_tamper(
        "rogue_tsa_cert_swap",
        lambda d: None,
        override_trust=rogue_tsa.cert_pem,
    )

    all_detected = all(item["detected"] for item in tamper_results.values())
    all_passed = bool(
        clean["verified"]
        and clean["w2_penny_drift"] == "0.00"
        and clean["snapshot_verified"]
        and len(tamper_results) == 7
        and all_detected
    )
    return {
        "anchor_id": anchored["anchor_id"],
        "leaf_count": anchored["leaf_count"],
        "artifact_count": anchored["artifact_count"],
        "clean_verification": clean,
        "tamper_scenarios": tamper_results,
        "all_tamper_detected": all_detected,
        "all_passed": all_passed,
    }

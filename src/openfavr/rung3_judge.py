"""Outside Judge 10: Rung 3 Verification (PII Encryption, Snapshot Refresh, Multi-State DOI, CPA Binder & Self-Hosting)."""

from __future__ import annotations

import hashlib
import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pymupdf
import yaml

from .auth import AuthError
from .crypto import PiiDecryptionError, PiiVault
from .data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotIntegrityError, SnapshotStore
from .dec_page_parser import compute_vin_with_check_digit, generate_sample_dec_page_pdf
from .io_helpers import load_program_config, load_roster_csv
from .ledger import FavrLedger
from .models import Employee, FavrProgramConfig, Locality
from .openratebook.multistate import ingest_state_doi_csv
from .portal import FavrPortalService
from .refresh import build_quarterly_snapshot
from .signoff_pack import build_prelaunch_signoff_pack
from .web import api_health, api_ready


REPO_ROOT = Path(__file__).resolve().parents[2]


def run_rung3_enterprise_judge(work_dir: Path | str | None = None) -> dict[str, Any]:
    """Run Outside Judge 10 verifying all Rung 3 capabilities end-to-end."""
    if work_dir is None:
        with tempfile.TemporaryDirectory(prefix="openfavr_rung3_judge_") as tmp:
            return _run_in_dir(Path(tmp))
    return _run_in_dir(Path(work_dir))


def _run_in_dir(root: Path) -> dict[str, Any]:
    # ------------------------------------------------------------------
    # Judge 10A: AES-256-GCM PII Encryption at Rest & Key Rotation
    # ------------------------------------------------------------------
    enc_db = root / "encrypted_portal.sqlite"
    k1 = PiiVault.generate_key()
    v1 = PiiVault(k1, key_id="k1")
    svc = FavrPortalService(enc_db, pii_vault=v1)

    svc.auth.create_user("U-ADM", "admin@company.com", "admin")
    svc.auth.create_user("U-DRV1", "driver1@company.com", "driver", employee_id="E-ENC-1")
    svc.auth.create_user("U-DRV2", "driver2@company.com", "driver", employee_id="E-ENC-2")

    adm_tok, _ = svc.auth.exchange_magic_link(svc.auth.issue_magic_link("admin@company.com"))
    drv1_tok, _ = svc.auth.exchange_magic_link(svc.auth.issue_magic_link("driver1@company.com"))
    drv2_tok, _ = svc.auth.exchange_magic_link(svc.auth.issue_magic_link("driver2@company.com"))

    prog = FavrProgramConfig(
        program_name="Rung 3 Encrypted Program",
        tax_year=2026,
        standard_vehicle_id="toyota_rav4_le_2026",
        retention_years=4,
    )
    emps = [
        Employee(
            employee_id="E-ENC-1",
            name="Elena Vance",
            residence=Locality(city="San Francisco", state="CA", zip_code="94107"),
            driving_territory=Locality(city="San Francisco", state="CA", zip_code="94107"),
            hire_date=date(2026, 1, 1),
        ),
        Employee(
            employee_id="E-ENC-2",
            name="Marcus Chen",
            residence=Locality(city="Dallas", state="TX", zip_code="75201"),
            driving_territory=Locality(city="Dallas", state="TX", zip_code="75201"),
            hire_date=date(2026, 1, 1),
        ),
    ]
    svc.setup_program_and_roster(adm_tok, "MAIN", prog, emps)

    secret_vin = compute_vin_with_check_digit("1FA6P8CF0H5300001")
    secret_policy = "POL-SECRET-998877"
    dec_bytes = generate_sample_dec_page_pdf(
        output_path=None,
        carrier="GEICO",
        policy_number=secret_policy,
        named_insured="Elena Vance",
        vin=secret_vin,
        effective_date=date(2026, 1, 1),
        expiration_date=date(2026, 12, 31),
    )
    expected_pdf_sha = hashlib.sha256(dec_bytes).hexdigest()

    onboard_res = svc.driver_onboard_section_606(
        token=drv1_tok,
        program_id="MAIN",
        employee_id="E-ENC-1",
        vin=secret_vin,
        make="Toyota",
        model="RAV4",
        model_year=2026,
        purchase_or_cap_cost=Decimal("31500.00"),
        odometer_reading=1200,
        dec_page_pdf_bytes=dec_bytes,
        signer_name="Elena Vance",
        submitted_date=date(2026, 1, 10),
        coverage_start_date=date(2026, 1, 1),
    )

    raw_db_bytes = enc_db.read_bytes()
    plaintext_absent = (
        secret_vin.encode("ascii") not in raw_db_bytes
        and secret_policy.encode("ascii") not in raw_db_bytes
        and b"Elena Vance" not in raw_db_bytes
        and b"%PDF-" not in raw_db_bytes
    )

    doc_own = svc.get_driver_document(drv1_tok, onboard_res["document_id"])
    doc_own_ok = (
        doc_own["sha256"] == expected_pdf_sha
        and doc_own["content_bytes"] == dec_bytes
        and doc_own["encrypted"] is True
    )
    cross_doc_blocked = False
    try:
        svc.get_driver_document(drv2_tok, onboard_res["document_id"])
    except AuthError as exc:
        cross_doc_blocked = exc.status_code == 403

    wrong_vault = PiiVault(PiiVault.generate_key(), key_id="wrong")
    wrong_key_rejected = False
    try:
        FavrLedger(enc_db, pii_vault=wrong_vault).list_employees()
    except PiiDecryptionError:
        wrong_key_rejected = True

    k2 = PiiVault.generate_key()
    v2_with_fallback = PiiVault(k2, key_id="k2", fallback_keys={"k1": k1})
    rotate_counts = svc.ledger.rotate_pii_key(v2_with_fallback)
    v2_only = PiiVault(k2, key_id="k2")
    rotated_ledger = FavrLedger(enc_db, pii_vault=v2_only)
    rotated_emps = rotated_ledger.list_employees()
    rotated_decls = rotated_ledger.list_declarations(employee_id="E-ENC-1")
    rotated_doc = rotated_ledger.get_document(onboard_res["document_id"])

    old_key_rejected_after_rotation = False
    try:
        FavrLedger(enc_db, pii_vault=v1).list_employees()
    except PiiDecryptionError:
        old_key_rejected_after_rotation = True

    j10a_ok = (
        onboard_res["pii_encrypted"] is True
        and plaintext_absent
        and doc_own_ok
        and cross_doc_blocked
        and wrong_key_rejected
        and rotate_counts == {"employees": 2, "declarations": 1, "mileage_trips": 0, "documents": 1}
        and len(rotated_emps) == 2
        and rotated_decls[0].vin == secret_vin
        and rotated_doc["content_bytes"] == dec_bytes
        and old_key_rejected_after_rotation
    )

    # ------------------------------------------------------------------
    # Judge 10B: Quarterly Snapshot Refresh Pipeline & Integrity Seal
    # ------------------------------------------------------------------
    refreshed_dir = root / "snapshots" / "2027-q1"

    def mock_http_get(url: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
        assert "eia.gov" in url
        return {
            "response": {
                "data": [
                    {"duoarea": "NUS", "period": "2027-03-29", "value": "3.680"},
                    {"duoarea": "R10", "period": "2027-03-29", "value": "3.610"},
                    {"duoarea": "R20", "period": "2027-03-29", "value": "3.340"},
                    {"duoarea": "R30", "period": "2027-03-29", "value": "3.190"},
                    {"duoarea": "R40", "period": "2027-03-29", "value": "3.510"},
                    {"duoarea": "R50", "period": "2027-03-29", "value": "4.890"},
                    {"duoarea": "SCA", "period": "2027-03-29", "value": "5.420"},
                    {"duoarea": "SNY", "period": "2027-03-29", "value": "3.920"},
                    {"duoarea": "STX", "period": "2027-03-29", "value": "3.150"},
                ]
            }
        }

    def mock_http_post(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        assert "bls.gov" in url
        return {
            "status": "REQUEST_SUCCEEDED",
            "Results": {
                "series": [
                    {
                        "seriesID": "CUUR0000SETE",
                        "data": [{"year": "2027", "period": "M02", "value": "885.50"}],
                    },
                    {
                        "seriesID": "CUUR0000SETD",
                        "data": [
                            {"year": "2027", "period": "M02", "value": "412.00"},
                            {"year": "2026", "period": "M10", "value": "400.00"},
                        ],
                    },
                ]
            },
        }

    refresh_res = build_quarterly_snapshot(
        base_snapshot_dir=DEFAULT_SNAPSHOT_DIR,
        target_snapshot_dir=refreshed_dir,
        snapshot_id="2027-q1",
        eia_api_key="test-eia-key",
        live=True,
        http_get=mock_http_get,
        http_post=mock_http_post,
    )
    ref_store = SnapshotStore(refreshed_dir, verify=True, apply_bls_insurance_cpi=True)
    ca_fuel, _ = ref_store.get_fuel_price("CA")
    expected_cpi = Decimal("1.2367")  # 885.50 / 716.01 -> 1.2367
    cpi_info = ref_store.get_bls_insurance_cpi_info()

    fuel_target = refreshed_dir / refresh_res["fuel_file"]
    fuel_target.write_text(fuel_target.read_text(encoding="utf-8") + " ", encoding="utf-8")
    tamper_detected = False
    try:
        SnapshotStore(refreshed_dir, verify=True)
    except SnapshotIntegrityError:
        tamper_detected = True

    j10b_ok = (
        refresh_res["verified"] is True
        and refresh_res["snapshot_id"] == "2027-q1"
        and ca_fuel == Decimal("5.420")
        and Decimal(str(cpi_info["latest_factor"])) == expected_cpi
        and tamper_detected
    )

    # ------------------------------------------------------------------
    # Judge 10C: Multi-State OpenRatebook Ingestion (TX, FL, NY, IL)
    # ------------------------------------------------------------------
    multi_db = root / "multistate_openratebook.sqlite"
    fixtures = {
        "TX": (
            "tx_helpinsure.csv",
            "CompanyName,ZipCode,County,AnnualPremium,MarketShareWeight,EffectiveDate\n"
            "State Farm Mutual,75201,Dallas,2800.00,0.60,2026-01-01\n"
            "Progressive County,75201,Dallas,3200.00,0.40,2026-01-01\n",
            "75201",
            Decimal("2960.00"),
            "TX-TDI-HELPINSURE",
        ),
        "FL": (
            "fl_choices.csv",
            "Insurer,ZIP,County,AnnualPremium,MarketShareWeight,EffectiveDate\n"
            "GEICO General,33131,Miami-Dade,4100.00,0.50,2026-01-01\n"
            "Progressive Select,33131,Miami-Dade,4500.00,0.50,2026-01-01\n",
            "33131",
            Decimal("4300.00"),
            "FL-OIR-CHOICES",
        ),
        "NY": (
            "ny_dfs.csv",
            "Carrier,ZipCode,Region,AnnualPremium,MarketShareWeight,EffectiveDate\n"
            "GEICO Indemnity,10001,Manhattan,3900.00,0.55,2026-01-01\n"
            "Allstate Fire,10001,Manhattan,4300.00,0.45,2026-01-01\n",
            "10001",
            Decimal("4080.00"),
            "NY-DFS-GUIDE",
        ),
        "IL": (
            "il_doi.csv",
            "Carrier,ZipCode,Territory,AnnualPremium,MarketShareWeight,SERFFTrackingNumber\n"
            "State Farm Illinois,60601,Cook-01,2500.00,0.70,ILDOI-STFM-2026\n"
            "Allstate Illinois,60601,Cook-01,3000.00,0.30,ILDOI-ALLS-2026\n",
            "60601",
            Decimal("2650.00"),
            "ILDOI-ALLS-2026",
        ),
    }

    multi_results: dict[str, Any] = {}
    multi_store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    for st, (fname, csv_body, zc, _, _) in fixtures.items():
        p = root / fname
        p.write_text(csv_body, encoding="utf-8")
        ingest_state_doi_csv(st, p, multi_db, data_origin="synthetic_fixture_test")

    store_with_multi = SnapshotStore(DEFAULT_SNAPSHOT_DIR, ratebook_db=multi_db)
    all_multi_ok = True
    for st, (_, _, zc, exp_prem, exp_cite) in fixtures.items():
        prem, gran, _, cites = store_with_multi.get_insurance_estimate_with_citations(
            city="Test", state=st, vehicle_class="compact_suv", zip_code=zc
        )
        ok = prem == exp_prem and gran == "serff_zip_filed" and exp_cite in cites
        all_multi_ok = all_multi_ok and ok
        multi_results[st] = {"annual_premium": str(prem), "granularity": gran, "citations": cites, "ok": ok}

    j10c_ok = all_multi_ok

    # ------------------------------------------------------------------
    # Judge 10D: CPA & Employment Counsel Pre-Launch Sign-Off Pack
    # ------------------------------------------------------------------
    demo_dir = REPO_ROOT / "examples" / "demo_fleet"
    demo_prog = load_program_config(demo_dir / "program.yaml")
    demo_emps = load_roster_csv(demo_dir / "roster.csv")
    signoff_out = root / "signoff_pack"
    signoff_res = build_prelaunch_signoff_pack(
        program=demo_prog,
        employees=demo_emps,
        store=multi_store,
        output_dir=signoff_out,
        as_of_date=date(2026, 12, 5),
        pii_encryption_enabled=True,
    )
    pdf_doc = pymupdf.open(signoff_res["binder_pdf"])
    pdf_text = "\n".join(page.get_text() for page in pdf_doc)
    pdf_pages = len(pdf_doc)
    pdf_doc.close()

    j10d_ok = (
        pdf_pages >= 2
        and multi_store.manifest_sha256[:16] in pdf_text
        and "2802" in pdf_text
        and "CPA Reviewer Name" in pdf_text
        and Path(signoff_res["checklist_json"]).exists()
    )

    # ------------------------------------------------------------------
    # Judge 10E: Docker Self-Hosting Files + /health & /ready Endpoints
    # ------------------------------------------------------------------
    dockerfile_txt = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    compose_data = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    dockerignore_exists = (REPO_ROOT / ".dockerignore").exists()
    env_example_txt = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")

    health_res = api_health()
    ready_res = api_ready()

    j10e_ok = (
        "USER openfavr" in dockerfile_txt
        and "HEALTHCHECK" in dockerfile_txt
        and "8000" in dockerfile_txt
        and "openfavr" in compose_data.get("services", {})
        and dockerignore_exists
        and "OPENFAVR_PII_KEY" in env_example_txt
        and health_res.get("status") == "ok"
        and ready_res.get("ready") is True
    )

    return {
        "judge_10a_pii_encryption_and_rotation": {
            "passed": j10a_ok,
            "plaintext_absent_in_raw_sqlite": plaintext_absent,
            "own_document_roundtrip_ok": doc_own_ok,
            "cross_driver_doc_blocked_403": cross_doc_blocked,
            "wrong_key_rejected": wrong_key_rejected,
            "rotation_counts": rotate_counts,
            "old_key_rejected_after_rotation": old_key_rejected_after_rotation,
        },
        "judge_10b_quarterly_snapshot_refresh": {
            "passed": j10b_ok,
            "snapshot_id": refresh_res["snapshot_id"],
            "ca_fuel_usd_gal": str(ca_fuel),
            "bls_insurance_cpi_factor": cpi_info.get("latest_factor"),
            "tamper_detected": tamper_detected,
        },
        "judge_10c_multistate_openratebook": {
            "passed": j10c_ok,
            "states": multi_results,
        },
        "judge_10d_cpa_prelaunch_signoff_binder": {
            "passed": j10d_ok,
            "pdf_pages": pdf_pages,
            "gate_counts": signoff_res["gate_counts"],
        },
        "judge_10e_self_hosting_and_probes": {
            "passed": j10e_ok,
            "health": health_res,
            "ready": ready_res,
        },
        "all_passed": j10a_ok and j10b_ok and j10c_ok and j10d_ok and j10e_ok,
    }

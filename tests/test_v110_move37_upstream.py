"""v1.1.0 Test Suite — Move 37 (.ics Calendar Trip Harvester) & Upstream (WebCrypto Audit Passport)."""

from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from openfavr.audit_passport import build_audit_passport_html
from openfavr.calendar_harvester import harvest_ics_trips, harvested_trips_to_csv, parse_ics_events
from openfavr.cli import main as cli_main
from openfavr.data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotStore
from openfavr.dec_page_parser import compute_vin_with_check_digit, generate_sample_dec_page_pdf
from openfavr.merkle_tsa import LocalTsaAuthority
from openfavr.models import Employee, FavrProgramConfig, Locality, q_cent
from openfavr.offline_verifier import export_self_proving_bundle, verify_self_proving_bundle
from openfavr.portal import FavrPortalService
from openfavr.web import app
from openfavr.zip_geo import _haversine_miles


def _admin_bearer(svc: FavrPortalService, email: str = "adm@test.com") -> str:
    ml = svc.auth.issue_magic_link(email)
    tok, _ = svc.auth.exchange_magic_link(ml)
    return f"Bearer {tok}"


def _sample_ics() -> str:
    return "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//OpenFAVR Test//EN",
            "BEGIN:VEVENT",
            "UID:evt-stop1-20260115",
            "DTSTART;TZID=America/Chicago:20260115T090000",
            "SUMMARY:Acme Corp — Quarterly Audit Review",
            "LOCATION:3100 McKinney Ave\\, Dallas\\,",
            " TX 75219",
            "DESCRIPTION:Reviewed fleet safety logs\\nSigned service renewal.",
            "STATUS:CONFIRMED",
            "END:VEVENT",
            "BEGIN:VEVENT",
            "UID:evt-stop2-20260115",
            "DTSTART:20260115T140000Z",
            "SUMMARY:Northrop Field Inspection",
            "LOCATION:5200 N O'Connor Blvd, Irving, TX 75039",
            "STATUS:CONFIRMED",
            "END:VEVENT",
            "BEGIN:VEVENT",
            "UID:evt-virtual-zoom",
            "DTSTART:20260115T110000Z",
            "SUMMARY:Weekly Sync",
            "LOCATION:https://us06web.zoom.us/j/123456789",
            "STATUS:CONFIRMED",
            "END:VEVENT",
            "BEGIN:VEVENT",
            "UID:evt-cancelled",
            "DTSTART:20260115T160000Z",
            "SUMMARY:Cancelled Client Demo",
            "LOCATION:100 Main St, Fort Worth, TX 76102",
            "STATUS:CANCELLED",
            "END:VEVENT",
            "BEGIN:VEVENT",
            "UID:evt-personal-dentist",
            "DTSTART;VALUE=DATE:20260116",
            "SUMMARY:Dentist Cleaning Appointment",
            "LOCATION:4500 Lovers Ln, Dallas, TX 75225",
            "STATUS:CONFIRMED",
            "END:VEVENT",
            "BEGIN:VEVENT",
            "UID:evt-vague-purpose",
            "DTSTART:20260117T100000Z",
            "SUMMARY:Meeting",
            "LOCATION:700 N Pearl St, Dallas, TX 75201",
            "STATUS:CONFIRMED",
            "END:VEVENT",
            "BEGIN:VEVENT",
            "UID:evt-office-stop",
            "DTSTART:20260118T083000Z",
            "SUMMARY:Staff Check-in",
            "LOCATION:1201 Elm St, Dallas, TX 75202",
            "STATUS:CONFIRMED",
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]
    )


def test_move37_ics_parser_filtering_circuity_and_rev_rul_99_7() -> None:
    """Move 37: RFC 5545 unfolding, virtual/cancelled/personal filtering, ZCTA x 1.22 chaining, and Rev. Rul. 99-7."""
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    assert store.zip_geo is not None
    ics_text = _sample_ics()

    parsed = parse_ics_events(ics_text)
    assert len(parsed) == 7
    assert "TX 75219" in parsed[0].location  # folded continuation unfolded cleanly

    # Qualifying Home Office (75201): Stop 1 (75219), Stop 2 (75039) on Jan 15 -> 3 chained legs!
    res = harvest_ics_trips(
        ics_text,
        employee_id="E1",
        home_zip="75201",
        zip_geo=store.zip_geo,
        received_date=date(2026, 1, 20),
    )
    assert res["rev_rul_99_7_mode"] == "qualifying_home_office_rev_rul_99_7"
    assert res["skipped_count"] == 3  # zoom + cancelled + dentist
    skipped_cls = {s["uid"]: s["classification"] for s in res["skipped_events"]}
    assert skipped_cls["evt-virtual-zoom"] == "virtual_meeting"
    assert skipped_cls["evt-cancelled"] == "cancelled"
    assert skipped_cls["evt-personal-dentist"] == "personal"

    # Jan 15 legs: 75201 -> 75219 -> 75039 -> 75201
    jan15_legs = [c for c in res["candidates"] if c["trip_date"] == "2026-01-15"]
    assert len(jan15_legs) == 3
    z1 = store.zip_geo.resolve_zip("75201")[0]
    z2 = store.zip_geo.resolve_zip("75219")[0]
    z3 = store.zip_geo.resolve_zip("75039")[0]
    exp_leg1 = q_cent(Decimal(str(_haversine_miles(z1.lat, z1.lon, z2.lat, z2.lon))) * Decimal("1.22"))
    exp_leg2 = q_cent(Decimal(str(_haversine_miles(z2.lat, z2.lon, z3.lat, z3.lon))) * Decimal("1.22"))
    exp_leg3 = q_cent(Decimal(str(_haversine_miles(z3.lat, z3.lon, z1.lat, z1.lon))) * Decimal("1.22"))
    assert Decimal(jan15_legs[0]["estimated_miles"]) == exp_leg1
    assert Decimal(jan15_legs[1]["estimated_miles"]) == exp_leg2
    assert Decimal(jan15_legs[2]["estimated_miles"]) == exp_leg3
    assert all(c["selected_by_default"] is True for c in jan15_legs)

    # Jan 17 vague purpose ("Meeting") & same-ZIP -> flagged needs_review & unselected by default
    jan17_legs = [c for c in res["candidates"] if c["trip_date"] == "2026-01-17"]
    assert jan17_legs[0]["needs_review"] is True
    assert "vague_business_purpose" in jan17_legs[0]["review_reasons"]
    assert jan17_legs[0]["selected_by_default"] is False

    # Regular office mode (75202): excludes 75202 stop as commute & anchors travel at 75202
    reg_res = harvest_ics_trips(
        ics_text,
        employee_id="E1",
        home_zip="75201",
        regular_office_zip="75202",
        zip_geo=store.zip_geo,
        received_date=date(2026, 1, 20),
    )
    assert reg_res["rev_rul_99_7_mode"] == "regular_office_anchored_rev_rul_99_7"
    assert not any(c["trip_date"] == "2026-01-18" for c in reg_res["candidates"])
    assert any(s["uid"] == "evt-office-stop" and s["classification"] == "commute_excluded" for s in reg_res["skipped_events"])


def test_move37_portal_pwa_endpoints_token_lifecycle_and_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Move 37: Portal & action-token .ics preview/confirm, idempotency, 60-day check, audit chain, and CLI."""
    db_file = tmp_path / "move37.sqlite"
    monkeypatch.setenv("OPENFAVR_PRODUCTION", "0")
    monkeypatch.setenv("OPENFAVR_PORTAL_DB", str(db_file))

    svc = FavrPortalService(db_file)
    svc.auth.create_user("ADM", "adm@test.com", "admin")
    tok = _admin_bearer(svc)
    prog = FavrProgramConfig(program_name="Move37 Fleet", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    emps = [
        Employee(
            employee_id=f"M37_E{i}",
            name=f"Driver M37_{i}",
            residence=Locality(city="Dallas", state="TX", zip_code="75201"),
            driving_territory=Locality(city="Dallas", state="TX", zip_code="75201"),
            hire_date=date(2025, 1, 1),
        )
        for i in range(1, 6)
    ]
    svc.setup_program_and_roster(tok, "MAIN", prog, emps)
    for idx, emp in enumerate(emps):
        vin = compute_vin_with_check_digit(f"1FA6P8CF0R5{idx + 20:06d}")
        pdf = generate_sample_dec_page_pdf(
            tmp_path / f"d_{emp.employee_id}.pdf", "Progressive", f"PM-{idx}", emp.name, vin, date(2026, 1, 1), date(2026, 12, 31)
        )
        svc.driver_onboard_section_606(
            tok, "MAIN", emp.employee_id, vin, "Toyota", "RAV4", 2025, Decimal("32000.00"), 10000, pdf, emp.name,
            submitted_date=date(2026, 1, 5), coverage_start_date=date(2026, 1, 1),
        )

    client = TestClient(app)
    ics_text = _sample_ics()

    # 1. Portal preview & confirm (using controlled Jan 20 date)
    r_prev = client.post(
        "/api/portal/driver/calendar-ics/preview",
        headers={"Authorization": tok},
        json={"program_id": "MAIN", "employee_id": "M37_E1", "ics_text": ics_text, "as_of_date": "2026-01-20"},
    )
    assert r_prev.status_code == 200, r_prev.text
    prev = r_prev.json()
    selected = [c for c in prev["candidates"] if c["selected_by_default"]]
    assert len(selected) == 5

    r_conf = client.post(
        "/api/portal/driver/calendar-ics/confirm",
        headers={"Authorization": tok},
        json={
            "program_id": "MAIN",
            "employee_id": "M37_E1",
            "trips": selected,
            "ics_sha256": prev["ics_sha256"],
            "as_of_date": "2026-01-20",
        },
    )
    assert r_conf.status_code == 200, r_conf.text
    assert r_conf.json()["valid_trip_count"] == 5
    assert Decimal(r_conf.json()["total_valid_miles"]) == Decimal(prev["default_estimated_miles"])

    # Re-confirm is idempotent -> same 5 deterministic trip IDs in ledger
    client.post(
        "/api/portal/driver/calendar-ics/confirm",
        headers={"Authorization": tok},
        json={
            "program_id": "MAIN",
            "employee_id": "M37_E1",
            "trips": selected,
            "ics_sha256": prev["ics_sha256"],
            "as_of_date": "2026-01-20",
        },
    )
    stored_e1 = svc.ledger.list_trips(employee_id="M37_E1")
    assert len(stored_e1) == 5

    # Audit event logged with ics_sha256
    cal_evs = [json.loads(ev["payload_json"]) for ev in svc.auth.list_audit_events() if ev["action"] == "calendar_ics_trips_confirmed"]
    assert cal_evs and cal_evs[0]["ics_sha256"] == prev["ics_sha256"]

    # 2. Single-use Action token lifecycle for M37_E2:
    # Preview does NOT consume token; confirming stale/late trip (0 valid) preserves token; confirming valid consumes token
    act_tok = svc.auth.issue_action_token(
        employee_id="M37_E2", program_id="MAIN", action_type="mileage_upload", ttl_hours=24, single_use=True
    )
    r_act_prev = client.post(
        f"/api/action/{act_tok}/calendar-ics/preview",
        json={"ics_text": ics_text, "as_of_date": "2026-01-20"},
    )
    assert r_act_prev.status_code == 200, r_act_prev.text
    act_cands = [c for c in r_act_prev.json()["candidates"] if c["selected_by_default"]]

    # Attempt confirming with late receipt date (100 days after Jan 15 -> 2026-04-25) -> 0 accepted, token preserved!
    r_late = client.post(
        f"/api/action/{act_tok}/calendar-ics/confirm",
        json={"trips": act_cands, "as_of_date": "2026-04-25"},
    )
    assert r_late.status_code == 200
    assert r_late.json()["valid_trip_count"] == 0
    assert r_late.json()["token_consumed"] is False

    # Now confirm cleanly within 60-day window -> accepted & single-use token consumed; replay rejected with 401
    r_act_ok = client.post(
        f"/api/action/{act_tok}/calendar-ics/confirm",
        json={"trips": act_cands, "as_of_date": "2026-01-20"},
    )
    assert r_act_ok.status_code == 200
    assert r_act_ok.json()["valid_trip_count"] == 5
    assert r_act_ok.json()["token_consumed"] is True

    r_replay = client.post(f"/api/action/{act_tok}/calendar-ics/preview", json={"ics_text": ics_text})
    assert r_replay.status_code == 401

    # 3. CLI openfavr calendar harvest
    ics_file = tmp_path / "feed.ics"
    ics_file.write_text(ics_text, encoding="utf-8")
    out_csv = tmp_path / "harvested.csv"
    runner = CliRunner()
    res_cli = runner.invoke(
        cli_main, ["calendar", "harvest", str(ics_file), "--home-zip", "75201", "--employee-id", "E9", "--out-csv", str(out_csv)]
    )
    assert res_cli.exit_code == 0, res_cli.output
    assert out_csv.is_file() and "E9-ICS-" in out_csv.read_text(encoding="utf-8")


def test_upstream_audit_passport_zero_deps_webcrypto_and_tamper_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Upstream: Single-file zero-dependency WebCrypto audit_passport.html verifies & catches tampering in real Node.js."""
    db_file = tmp_path / "upstream.sqlite"
    monkeypatch.setenv("OPENFAVR_PRODUCTION", "0")
    monkeypatch.setenv("OPENFAVR_PORTAL_DB", str(db_file))

    svc = FavrPortalService(db_file)
    svc.auth.create_user("ADM", "adm@test.com", "admin")
    tok = _admin_bearer(svc)
    prog = FavrProgramConfig(program_name="Upstream Plan", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    emps = [
        Employee(
            employee_id=f"UP_E{i}",
            name=f"Driver UP_{i}",
            residence=Locality(city="Dallas", state="TX", zip_code="75201"),
            driving_territory=Locality(city="Dallas", state="TX", zip_code="75201"),
            hire_date=date(2025, 1, 1),
        )
        for i in range(1, 6)
    ]
    svc.setup_program_and_roster(tok, "MAIN", prog, emps)
    for idx, emp in enumerate(emps):
        vin = compute_vin_with_check_digit(f"1FA6P8CF0R5{idx + 30:06d}")
        pdf = generate_sample_dec_page_pdf(
            tmp_path / f"d_{emp.employee_id}.pdf", "Progressive", f"PU-{idx}", emp.name, vin, date(2026, 1, 1), date(2026, 12, 31)
        )
        svc.driver_onboard_section_606(
            tok, "MAIN", emp.employee_id, vin, "Toyota", "RAV4", 2025, Decimal("32000.00"), 10000, pdf, emp.name,
            submitted_date=date(2026, 1, 5), coverage_start_date=date(2026, 1, 1),
        )
        for mo in (1, 2):
            svc.driver_log_single_trip(
                tok, "MAIN", emp.employee_id, date(2026, mo, 15), "HQ", "Site", "Audit visit", Decimal("450.00"),
                submitted_date=date(2026, mo, 16),
            )
    svc.admin_close_month_and_export(tok, "MAIN", "2026-01", export_dir=tmp_path / "exports")
    svc.admin_close_month_and_export(tok, "MAIN", "2026-02", export_dir=tmp_path / "exports")

    tsa = LocalTsaAuthority.generate("Upstream TSA")
    anchored = export_self_proving_bundle(svc, tok, program_id="MAIN", tax_year=2026, output_dir=tmp_path / "bundles", local_tsa=tsa)
    b_dir = Path(anchored["bundle_dir"])
    passport_path = Path(anchored["passport_html"])
    assert passport_path.is_file()
    assert verify_self_proving_bundle(b_dir, trusted_tsa_cert_pem=tsa.cert_pem)["verified"] is True

    html_txt = passport_path.read_text(encoding="utf-8")
    # Zero external dependencies & zero interpolated innerHTML
    assert "<script src=" not in html_txt.lower()
    assert "<link " not in html_txt.lower()
    assert "fetch(" not in html_txt
    assert "innerHTML" not in html_txt

    # RBAC-gated portal passport endpoint & CLI command
    client = TestClient(app)
    r_unauth = client.get(f"/api/portal/auditor/anchors/{anchored['anchor_id']}/passport")
    assert r_unauth.status_code == 401
    r_ok = client.get(f"/api/portal/auditor/anchors/{anchored['anchor_id']}/passport", headers={"Authorization": tok})
    assert r_ok.status_code == 200
    assert "OpenFAVRPassport" in r_ok.text

    cli_out = tmp_path / "cli_passport.html"
    r_cli = CliRunner().invoke(cli_main, ["audit", "build-passport", str(b_dir), "--out", str(cli_out)])
    assert r_cli.exit_code == 0, r_cli.output
    assert cli_out.is_file()

    # Execute actual WebCrypto verification in Node.js (crypto.subtle) on clean & tampered bundles!
    if shutil.which("node") is None:
        pytest.fail("Node.js is required to verify WebCrypto audit_passport.html")

    m_data = re.search(r'<script id="openfavr-passport-data" type="application/json">(.*?)</script>', html_txt, re.S)
    m_ver = re.search(r'<script id="openfavr-passport-verifier">(.*?)</script>', html_txt, re.S)
    assert m_data is not None and m_ver is not None
    raw_json = m_data.group(1).replace("<\\/", "</")
    ver_js = m_ver.group(1)

    node_runner = tmp_path / "verify_passport_node.mjs"
    node_runner.write_text(
        f"""
{ver_js}
import fs from "node:fs";
const payload = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const mode = process.argv[3] || "clean";
const filesMap = globalThis.OpenFAVRPassport.decodeEmbeddedBundle(payload);
if (mode === "tamper_csv") {{
  const csvKey = Object.keys(filesMap).find(k => k.endsWith(".csv"));
  filesMap[csvKey][0] ^= 0x01;
}} else if (mode === "tamper_w2") {{
  const w2 = JSON.parse(new TextDecoder().decode(filesMap["w2_summary.json"]));
  w2[0].annual_nontaxable_reimbursement = "999999.00";
  filesMap["w2_summary.json"] = new TextEncoder().encode(JSON.stringify(w2, null, 2));
}} else if (mode === "tamper_audit") {{
  const evs = JSON.parse(new TextDecoder().decode(filesMap["audit_events.json"]));
  evs[0].action = "tampered_action";
  filesMap["audit_events.json"] = new TextEncoder().encode(JSON.stringify(evs, null, 2));
}}
const rep = await globalThis.OpenFAVRPassport.verifyBundle(filesMap, payload.expected_artifact_types);
console.log(JSON.stringify(rep));
""",
        encoding="utf-8",
    )
    payload_file = tmp_path / "embedded_payload.json"
    payload_file.write_text(raw_json, encoding="utf-8")

    clean_proc = subprocess.run(["node", str(node_runner), str(payload_file), "clean"], capture_output=True, text=True, check=True)
    clean_rep = json.loads(clean_proc.stdout)
    assert clean_rep["verified"] is True, clean_rep
    assert clean_rep["merkleRootMatch"] is True
    assert clean_rep["merkleRootSha256"] == anchored["merkle_root_sha256"]
    assert clean_rep["auditChainOk"] is True
    assert clean_rep["pennyDrift"] == "0.00"
    assert clean_rep["completenessStatus"] == "complete"
    assert clean_rep["tsrImprintMatch"] is True

    for t_mode in ("tamper_csv", "tamper_w2", "tamper_audit"):
        t_proc = subprocess.run(["node", str(node_runner), str(payload_file), t_mode], capture_output=True, text=True, check=True)
        t_rep = json.loads(t_proc.stdout)
        assert t_rep["verified"] is False, f"{t_mode} should have failed: {t_rep}"
        assert len(t_rep["errors"]) >= 1

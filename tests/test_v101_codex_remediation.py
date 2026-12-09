"""v1.0.1 Remediation Suite covering all 6 defects from the Codex v1.0.0 release review."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pymupdf
import pytest
from click.testing import CliRunner
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from fastapi.testclient import TestClient

from openfavr import db as db_mod
from openfavr.cli import main as cli_main
from openfavr.data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotStore
from openfavr.dec_page_parser import compute_vin_with_check_digit, generate_sample_dec_page_pdf
from openfavr.ledger import FavrLedger
from openfavr.merkle_tsa import LocalTsaAuthority
from openfavr.models import Employee, FavrProgramConfig, Locality, MileageTrip, StandardAutomobile, q_cent
from openfavr.offline_verifier import export_self_proving_bundle, verify_self_proving_bundle
from openfavr.pdf_renderer import render_section_607_pdf
from openfavr.portal import FavrPortalService
from openfavr.web import app
from openfavr.worker import run_worker_cycle, run_worker_loop
from openfavr.xray import run_shadow_xray


def _read_xlsx_sheet_cells(xlsx_path: Path, sheet_index: int = 3) -> dict[str, dict[str, str]]:
    """Read raw formula and cached value strings for each cell in xl/worksheets/sheet{sheet_index}.xml."""
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(xlsx_path) as zf:
        root = ET.fromstring(zf.read(f"xl/worksheets/sheet{sheet_index}.xml"))
    cells: dict[str, dict[str, str]] = {}
    for c in root.findall(".//m:c", ns):
        ref = c.attrib.get("r", "")
        f_el = c.find("m:f", ns)
        v_el = c.find("m:v", ns)
        cells[ref] = {
            "f": f_el.text if f_el is not None and f_el.text is not None else "",
            "v": v_el.text if v_el is not None and v_el.text is not None else "",
        }
    return cells

REPO_ROOT = Path(__file__).resolve().parents[1]


def _admin_bearer(svc: FavrPortalService, email: str = "adm@test.com") -> str:
    ml = svc.auth.issue_magic_link(email)
    tok, _ = svc.auth.exchange_magic_link(ml)
    return f"Bearer {tok}"


def _make_employees(count: int = 5, *, prefix: str = "MAIN", hire_date: date = date(2025, 1, 1)) -> list[Employee]:
    return [
        Employee(
            employee_id=f"{prefix}_E{i}",
            name=f"Driver {prefix}_{i}",
            residence=Locality(city="Dallas", state="TX", zip_code="75201"),
            driving_territory=Locality(city="Dallas", state="TX", zip_code="75201"),
            hire_date=hire_date,
        )
        for i in range(1, count + 1)
    ]


def test_fix_1_vin_renewal_metadata_and_new_vin_control(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fix #1 (Finding #4): Renewals preserve $28k/$30k basis & record declaration_type='annual'; new VIN stays 'initial'."""
    db_file = tmp_path / "renewal_meta.sqlite"
    monkeypatch.setenv("OPENFAVR_PRODUCTION", "0")
    monkeypatch.setenv("OPENFAVR_PORTAL_DB", str(db_file))
    svc = FavrPortalService(db_file)
    svc.auth.create_user("ADM", "adm@test.com", "admin")
    tok = _admin_bearer(svc)

    std_2025 = StandardAutomobile(
        id="std25", year=2025, make="Toyota", model="RAV4", vehicle_class="compact_suv",
        msrp=Decimal("30000.00"), fuel_type="gasoline", epa_combined_mpg=Decimal("30.0"),
    )
    prog_2025 = FavrProgramConfig(
        program_name="Renewal Meta Fleet", tax_year=2025, standard_vehicle_id="custom", custom_standard_auto=std_2025
    )
    emps = _make_employees(5)
    svc.setup_program_and_roster(tok, "MAIN", prog_2025, emps)

    client = TestClient(app)
    headers = {"Authorization": tok}
    vins = [compute_vin_with_check_digit(f"2T3P1RFV0PW{i:06d}") for i in range(1, 6)]

    for emp, vin in zip(emps, vins):
        pdf25 = generate_sample_dec_page_pdf(
            tmp_path / f"d25_{emp.employee_id}.pdf",
            carrier="Progressive",
            policy_number=f"POL25-{emp.employee_id}",
            named_insured=emp.name,
            vin=vin,
            effective_date=date(2025, 1, 1),
            expiration_date=date(2025, 12, 31),
        )
        # Enroll via HTTP endpoint (simulating portal browser form)
        r25 = client.post(
            "/api/portal/driver/section-606",
            headers=headers,
            json={
                "program_id": "MAIN",
                "employee_id": emp.employee_id,
                "vin": vin,
                "make": "Toyota",
                "model": "RAV4",
                "model_year": 2024,
                "purchase_or_cap_cost": "21000.00",
                "cost_as_new": "28000.00",
                "odometer_reading": 15000,
                "dec_page_pdf_b64": base64.b64encode(pdf25).decode("ascii"),
                "no_prohibited_depreciation_attested": True,
                "signer_name": emp.name,
                "submitted_date": "2025-01-15",
                "coverage_start_date": "2025-01-01",
            },
        )
        assert r25.status_code == 200, r25.text
        assert r25.json()["declaration_type"] == "initial"

    # Roll program to 2026 with $35,000 standard auto
    prog_2026 = FavrProgramConfig(
        program_name="Renewal Meta Fleet",
        tax_year=2026,
        standard_vehicle_id="custom",
        custom_standard_auto=std_2025.model_copy(update={"id": "std26", "year": 2026, "msrp": Decimal("35000.00")}),
    )
    svc.ledger.upsert_program("MAIN", prog_2026)

    for emp, vin in zip(emps, vins):
        pdf26 = generate_sample_dec_page_pdf(
            tmp_path / f"d26_{emp.employee_id}.pdf",
            carrier="Progressive",
            policy_number=f"POL26-{emp.employee_id}",
            named_insured=emp.name,
            vin=vin,
            effective_date=date(2026, 1, 1),
            expiration_date=date(2026, 12, 31),
        )
        # Blank cost_as_new and default/portal form submission
        r26 = client.post(
            "/api/portal/driver/section-606",
            headers=headers,
            json={
                "program_id": "MAIN",
                "employee_id": emp.employee_id,
                "vin": vin,
                "make": "Toyota",
                "model": "RAV4",
                "model_year": 2024,
                "purchase_or_cap_cost": "21000.00",
                "cost_as_new": None,
                "odometer_reading": 29000,
                "dec_page_pdf_b64": base64.b64encode(pdf26).decode("ascii"),
                "no_prohibited_depreciation_attested": True,
                "signer_name": emp.name,
                "submitted_date": "2026-01-15",
                "coverage_start_date": "2026-01-01",
            },
        )
        assert r26.status_code == 200, r26.text
        j26 = r26.json()
        assert j26["declaration_type"] == "annual"
        assert j26["cost_meets_90pct"] is True
        assert j26["compliant_on_submission"] is True

    # Stored declarations & audit trail must distinguish initial vs annual renewal and keep $28k/$30k
    e1_decls = svc.ledger.list_declarations("MAIN_E1")
    assert [d.declaration_type for d in e1_decls] == ["initial", "annual"]
    assert e1_decls[1].cost_as_new == Decimal("28000.00")
    assert e1_decls[1].first_year_standard_auto_cost == Decimal("30000.00")
    assert e1_decls[1].first_allowance_year == 2025

    esign_evs = [
        json.loads(ev["payload_json"])
        for ev in svc.auth.list_audit_events(limit=500)
        if ev["action"] == "section_606_esigned"
    ]
    assert any(p.get("declaration_type") == "initial" for p in esign_evs)
    assert any(p.get("declaration_type") == "annual" for p in esign_evs)

    # January closes compliant
    jan = svc.ledger.close_month("MAIN", "2026-01", SnapshotStore(DEFAULT_SNAPSHOT_DIR))
    assert jan["plan_compliant"] is True

    # Control: brand-new VIN for MAIN_E1 must stay declaration_type == "initial"
    new_vin = compute_vin_with_check_digit("1FA6P8CF0T5000099")
    pdf_new = generate_sample_dec_page_pdf(
        tmp_path / "new_vin.pdf",
        carrier="Progressive",
        policy_number="POL-NEW",
        named_insured=emps[0].name,
        vin=new_vin,
        effective_date=date(2026, 1, 1),
        expiration_date=date(2026, 12, 31),
    )
    r_new = client.post(
        "/api/portal/driver/section-606",
        headers=headers,
        json={
            "program_id": "MAIN",
            "employee_id": "MAIN_E1",
            "vin": new_vin,
            "make": "Ford",
            "model": "Escape",
            "model_year": 2026,
            "purchase_or_cap_cost": "34000.00",
            "cost_as_new": "34000.00",
            "odometer_reading": 500,
            "dec_page_pdf_b64": base64.b64encode(pdf_new).decode("ascii"),
            "no_prohibited_depreciation_attested": True,
            "signer_name": emps[0].name,
            "submitted_date": "2026-01-15",
            "coverage_start_date": "2026-01-01",
        },
    )
    assert r_new.status_code == 200
    assert r_new.json()["declaration_type"] == "initial"

    # Legacy read-compatibility: an existing DB declaration row missing first_allowance_year / first_year_standard_auto_cost still reads and renews cleanly
    from openfavr.models import VehicleDeclaration

    legacy_vin = compute_vin_with_check_digit("1C4PJLAB0RW000088")
    legacy_decl = VehicleDeclaration(
        employee_id="MAIN_E2",
        declaration_type="initial",
        submitted_date=date(2024, 1, 10),
        coverage_start_date=date(2024, 1, 1),
        make="Jeep",
        model="Cherokee",
        model_year=2023,
        vin=legacy_vin,
        purchase_or_cap_cost=Decimal("28500.00"),
        cost_as_new=Decimal("28500.00"),
        insurance_limits_verified=True,
        policy_expiration_date=date(2026, 12, 31),
        odometer_reading=12000,
        no_prohibited_depreciation_attested=True,
        signer_name=emps[1].name,
    )
    svc.ledger.record_declaration("DECL-LEGACY-E2", legacy_decl)
    read_back = [d for d in svc.ledger.list_declarations("MAIN_E2") if d.vin == legacy_vin]
    assert len(read_back) == 1
    assert read_back[0].first_allowance_year is None
    pdf_leg = generate_sample_dec_page_pdf(
        tmp_path / "leg_vin.pdf", "Progressive", "POL-LEG", emps[1].name, legacy_vin, date(2026, 1, 1), date(2026, 12, 31)
    )
    r_leg = client.post(
        "/api/portal/driver/section-606",
        headers=headers,
        json={
            "program_id": "MAIN",
            "employee_id": "MAIN_E2",
            "vin": legacy_vin,
            "make": "Jeep",
            "model": "Cherokee",
            "model_year": 2023,
            "purchase_or_cap_cost": "20000.00",
            "cost_as_new": None,
            "odometer_reading": 24000,
            "dec_page_pdf_b64": base64.b64encode(pdf_leg).decode("ascii"),
            "no_prohibited_depreciation_attested": True,
            "signer_name": emps[1].name,
            "submitted_date": "2026-01-15",
            "coverage_start_date": "2026-01-01",
        },
    )
    assert r_leg.status_code == 200
    assert r_leg.json()["declaration_type"] == "annual"
    assert r_leg.json()["first_allowance_year"] == 2024


def test_fix_2_biweekly_schedule_26_paydays_and_boundary(tmp_path: Path) -> None:
    """Fix #2 (Finding #8): Biweekly schedule yields exact 26 paydays (Jan 14..Dec 30) with zero duplicates & Dec->Jan accrual."""
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    ledger = FavrLedger(tmp_path / "biweekly26.sqlite")
    prog = FavrProgramConfig(
        program_name="Biweekly Anchored",
        tax_year=2026,
        standard_vehicle_id="ford_f150_xl_2026",
        payment_cadence="biweekly",
        first_pay_date=date(2026, 1, 14),
    )
    ledger.upsert_program("MAIN", prog)
    emps = _make_employees(5)
    emps[1].hire_date = date(2026, 1, 10)  # Partial first pay period (starts inside 2026-01-01..2026-01-14)

    for idx, emp in enumerate(emps):
        ledger.upsert_employee(emp)
        vin = compute_vin_with_check_digit(f"1FTFW1E80TF{idx + 1:06d}")
        decl_path = tmp_path / f"decl_{emp.employee_id}.pdf"
        generate_sample_dec_page_pdf(
            decl_path, "Progressive", f"P-{idx}", emp.name, vin, date(2026, 1, 1), date(2026, 12, 31)
        )
        from openfavr.models import VehicleDeclaration

        ledger.record_declaration(
            f"D-{emp.employee_id}",
            VehicleDeclaration(
                employee_id=emp.employee_id,
                declaration_type="initial",
                submitted_date=emp.hire_date,
                coverage_start_date=emp.hire_date,
                make="Ford",
                model="F-150",
                model_year=2026,
                vin=vin,
                purchase_or_cap_cost=Decimal("42000.00"),
                insurance_limits_verified=True,
                policy_expiration_date=date(2026, 12, 31),
                odometer_reading=5000,
                no_prohibited_depreciation_attested=True,
                signer_name=emp.name,
            ),
        )
        for m in range(1, 13):
            ledger.record_trips(
                [
                    MileageTrip(
                        trip_id=f"T-{emp.employee_id}-{m}",
                        employee_id=emp.employee_id,
                        trip_date=date(2026, m, 15),
                        submitted_date=date(2026, m, 16),
                        origin="HQ",
                        destination="Site",
                        business_purpose="Field service",
                        miles=Decimal("900.00"),
                    )
                ]
            )
    for m in range(1, 13):
        ledger.close_month("MAIN", f"2026-{m:02d}", store)

    w2_e1 = next(w for w in ledger.annual_w2_summary(2026) if w["employee_id"] == "MAIN_E1")
    sched = w2_e1["period_depreciation_schedule"]
    expected_dates = [(date(2026, 1, 14) + timedelta(days=14 * k)).isoformat() for k in range(26)]
    assert expected_dates[0] == "2026-01-14" and expected_dates[-1] == "2026-12-30"
    assert [row["payment_date"] for row in sched] == expected_dates
    assert len(sched) == 26
    assert len({row["payment_date"] for row in sched}) == 26
    assert "2026-12-31" not in {row["payment_date"] for row in sched}

    # Verify Dec 31 boundary accrual reconciles 100% to sealed ledger annual_fixed_paid & depreciation
    boundary = w2_e1["next_year_pay_boundary_accrual"]
    assert boundary is not None
    assert boundary["payment_date"] == "2027-01-13"
    assert boundary["active_days"] == 1
    paid_2026_fix = q_cent(sum((Decimal(r["fixed_paid"]) for r in sched), Decimal("0.00")))
    paid_2026_dep = q_cent(sum((Decimal(r["depreciation_in_fixed"]) for r in sched), Decimal("0.00")))
    assert q_cent(paid_2026_fix + Decimal(boundary["fixed_paid"])) == Decimal(w2_e1["annual_fixed_paid"])
    assert q_cent(paid_2026_dep + Decimal(boundary["depreciation_in_fixed"])) == Decimal(w2_e1["annual_depreciation_in_fixed"])

    # Extracted §6.07 PDF contains all 26 unique biweekly paydays and boundary reconciliation
    pdf_path = render_section_607_pdf(prog, w2_e1, tmp_path / "sec607_biweekly.pdf")
    doc = pymupdf.open(str(pdf_path))
    txt = "\n".join(p.get_text("text") for p in doc)
    doc.close()
    for pd in expected_dates:
        assert pd in txt
    assert "2027-01-13" in txt
    assert f"${sched[0]['fixed_paid']}" in txt
    assert f"${sched[0]['depreciation_in_fixed']}" in txt
    assert f"${boundary['fixed_paid']}" in txt

    # Partial hire MAIN_E2 first period has 5 active days (Jan 10..14)
    w2_e2 = next(w for w in ledger.annual_w2_summary(2026) if w["employee_id"] == "MAIN_E2")
    assert w2_e2["period_depreciation_schedule"][0]["payment_date"] == "2026-01-14"
    assert w2_e2["period_depreciation_schedule"][0]["active_days"] == 5

    # Legacy biweekly plan (first_pay_date=None) defaults cleanly to 26 Jan-14-anchored paydays; monthly keeps 12 periods
    leg_ledger = FavrLedger(tmp_path / "legacy_cadences.sqlite")
    leg_prog = FavrProgramConfig(
        program_name="Legacy Biweekly",
        tax_year=2026,
        standard_vehicle_id="ford_f150_xl_2026",
        payment_cadence="biweekly",
        first_pay_date=None,
    )
    leg_ledger.upsert_program("MAIN", leg_prog)
    for idx, emp in enumerate(emps):
        leg_ledger.upsert_employee(emp)
        vin = compute_vin_with_check_digit(f"1FTFW1E80TF{idx + 20:06d}")
        from openfavr.models import VehicleDeclaration

        leg_ledger.record_declaration(
            f"DL-{emp.employee_id}",
            VehicleDeclaration(
                employee_id=emp.employee_id,
                declaration_type="initial",
                submitted_date=emp.hire_date,
                coverage_start_date=emp.hire_date,
                make="Ford",
                model="F-150",
                model_year=2026,
                vin=vin,
                purchase_or_cap_cost=Decimal("42000.00"),
                insurance_limits_verified=True,
                policy_expiration_date=date(2026, 12, 31),
                odometer_reading=5000,
                no_prohibited_depreciation_attested=True,
                signer_name=emp.name,
            ),
        )
        for m in range(1, 13):
            leg_ledger.record_trips(
                [
                    MileageTrip(
                        trip_id=f"TL-{emp.employee_id}-{m}",
                        employee_id=emp.employee_id,
                        trip_date=date(2026, m, 15),
                        submitted_date=date(2026, m, 16),
                        origin="HQ",
                        destination="Site",
                        business_purpose="Field service",
                        miles=Decimal("900.00"),
                    )
                ]
            )
    for m in range(1, 13):
        leg_ledger.close_month("MAIN", f"2026-{m:02d}", store)
    leg_w2 = next(w for w in leg_ledger.annual_w2_summary(2026) if w["employee_id"] == "MAIN_E1")
    assert [r["payment_date"] for r in leg_w2["period_depreciation_schedule"]] == expected_dates

    # Monthly cadence preserves 12 monthly entries
    mo_ledger = FavrLedger(tmp_path / "monthly12.sqlite")
    mo_prog = FavrProgramConfig(
        program_name="Monthly Plan",
        tax_year=2026,
        standard_vehicle_id="ford_f150_xl_2026",
        payment_cadence="monthly",
    )
    mo_ledger.upsert_program("MAIN", mo_prog)
    for idx, emp in enumerate(emps):
        mo_ledger.upsert_employee(emp)
        vin = compute_vin_with_check_digit(f"1FTFW1E80TF{idx + 40:06d}")
        from openfavr.models import VehicleDeclaration

        mo_ledger.record_declaration(
            f"DM-{emp.employee_id}",
            VehicleDeclaration(
                employee_id=emp.employee_id,
                declaration_type="initial",
                submitted_date=emp.hire_date,
                coverage_start_date=emp.hire_date,
                make="Ford",
                model="F-150",
                model_year=2026,
                vin=vin,
                purchase_or_cap_cost=Decimal("42000.00"),
                insurance_limits_verified=True,
                policy_expiration_date=date(2026, 12, 31),
                odometer_reading=5000,
                no_prohibited_depreciation_attested=True,
                signer_name=emp.name,
            ),
        )
        for m in range(1, 13):
            mo_ledger.record_trips(
                [
                    MileageTrip(
                        trip_id=f"TM-{emp.employee_id}-{m}",
                        employee_id=emp.employee_id,
                        trip_date=date(2026, m, 15),
                        submitted_date=date(2026, m, 16),
                        origin="HQ",
                        destination="Site",
                        business_purpose="Field service",
                        miles=Decimal("900.00"),
                    )
                ]
            )
    for m in range(1, 13):
        mo_ledger.close_month("MAIN", f"2026-{m:02d}", store)
    mo_w2 = next(w for w in mo_ledger.annual_w2_summary(2026) if w["employee_id"] == "MAIN_E1")
    assert len(mo_w2["period_depreciation_schedule"]) == 12


def test_fix_3_excel_partially_taxable_formulas_and_native_recalc(tmp_path: Path) -> None:
    """Fix #3 (Finding #16): Workbook formulas handle partially taxable payouts ($0.00 drift vs API for Feb, Aug, Dec1, Demo)."""
    client = TestClient(app)
    one_driver_csv = (
        "employee_id,name,city,state,zip_code,hire_date,projected_annual_business_miles,current_monthly_allowance\n"
        "X1,Solo Driver,Dallas,TX,75201,2026-01-01,12000,700.00\n"
    )
    feb_logs = "\n".join(
        ["trip_id,employee_id,trip_date,submitted_date,origin,destination,business_purpose,miles,classification"]
        + [f"F{i},X1,2026-02-{i+1:02d},2026-02-{i+2:02d},A,B,Sales,100,business" for i in range(1, 11)]
    )
    aug_logs = "\n".join(
        ["trip_id,employee_id,trip_date,submitted_date,origin,destination,business_purpose,miles,classification"]
        + [f"A{i},X1,2026-08-{i+1:02d},2026-08-{i+2:02d},A,B,Sales,100,business" for i in range(1, 11)]
    )

    expected = {
        "feb": {
            "logs": feb_logs,
            "gross": Decimal("6779.52"),
            "tax_free": Decimal("725.00"),
            "taxable": Decimal("6054.52"),
            "fica": Decimal("463.17"),
            "net": Decimal("4963.16"),
            "savings": Decimal("1799.91"),
            "th_delta": Decimal("-916.84"),
        },
        "aug": {
            "logs": aug_logs,
            "gross": Decimal("6779.52"),
            "tax_free": Decimal("760.00"),
            "taxable": Decimal("6019.52"),
            "fica": Decimal("460.49"),
            "net": Decimal("4973.66"),
            "savings": Decimal("1802.59"),
            "th_delta": Decimal("-906.34"),
        },
    }

    for tag, spec in expected.items():
        payload = {"mode": "flat_allowance", "csv_text": one_driver_csv, "mileage_logs_csv_text": spec["logs"]}
        api_res = client.post("/api/xray/analyze", json=payload).json()
        wb_resp = client.post("/api/xray/workbook.xlsx", json=payload)
        assert wb_resp.status_code == 200
        xlsx_path = tmp_path / f"xray_{tag}.xlsx"
        xlsx_path.write_bytes(wb_resp.content)

        cells = _read_xlsx_sheet_cells(xlsx_path, sheet_index=3)
        f_s2 = cells["S2"]["f"]
        f_t2 = cells["T2"]["f"]
        assert "V2" in f_s2, f"Expected S2 to reference partial taxable col V2, got {f_s2}"
        assert "V2" in f_t2, f"Expected T2 to reference partial taxable col V2, got {f_t2}"
        assert Decimal(cells["U2"]["v"]).quantize(Decimal("0.01")) == spec["tax_free"]
        assert Decimal(api_res["driver_rows"][0]["openfavr_annual_payout"]) == spec["gross"]
        assert Decimal(api_res["driver_rows"][0]["proposed_taxable"]) == spec["taxable"]
        assert Decimal(api_res["driver_rows"][0]["proposed_employer_fica"]) == spec["fica"]
        assert Decimal(api_res["driver_rows"][0]["proposed_employee_net"]) == spec["net"]
        assert Decimal(api_res["summary"]["annual_employer_cash_savings"]) == spec["savings"]
        assert Decimal(api_res["summary"]["annual_employee_take_home_gain"]) == spec["th_delta"]

        # Native Microsoft Excel recalculation if COM automation is present on host
        try:
            import win32com.client  # type: ignore[import-untyped]
        except ImportError:
            win32com = None
        if win32com is not None:
            excel = win32com.client.DispatchEx("Excel.Application")
            excel.Visible = False
            excel.DisplayAlerts = False
            try:
                book = excel.Workbooks.Open(str(xlsx_path.resolve()))
                book.Application.CalculateFullRebuild()
                s_drv = book.Worksheets("Driver Schedule")
                s_exec = book.Worksheets("Executive Summary")
                assert q_cent(Decimal(str(s_drv.Range("K2").Value))) == spec["gross"]
                assert q_cent(Decimal(str(s_drv.Range("V2").Value))) == spec["taxable"]
                assert q_cent(Decimal(str(s_drv.Range("S2").Value))) == spec["fica"]
                assert q_cent(Decimal(str(s_drv.Range("T2").Value))) == spec["net"]
                assert q_cent(Decimal(str(s_exec.Range("B13").Value))) == spec["savings"]
                assert q_cent(Decimal(str(s_exec.Range("B15").Value))) == spec["th_delta"]
                # Mutate editable Assumptions!B4 (Employer FICA Rate 7.65% -> 10.0%) and F2 (miles -> 20000) to prove live recalculation
                s_assump = book.Worksheets("Assumptions")
                old_s2 = Decimal(str(s_drv.Range("S2").Value))
                old_savings = Decimal(str(s_exec.Range("B13").Value))
                s_assump.Range("B4").Value = 0.10
                book.Application.CalculateFullRebuild()
                assert Decimal(str(s_drv.Range("S2").Value)) != old_s2
                assert Decimal(str(s_exec.Range("B13").Value)) != old_savings

                old_k2 = Decimal(str(s_drv.Range("K2").Value))
                s_drv.Range("F2").Value = 20000
                book.Application.CalculateFullRebuild()
                assert Decimal(str(s_drv.Range("K2").Value)) > old_k2
                book.Close(SaveChanges=False)
            finally:
                excel.Quit()

    # Keep December 1 hire case ($700 allowance, 15,000 miles -> $700.00 / $753.55 / 1,250 mi) & 6-driver demo case with $0.00 drift
    dec1_csv = (
        "employee_id,name,city,state,zip_code,hire_date,projected_annual_business_miles,current_monthly_allowance\n"
        "DEC1,Dec Hire,Dallas,TX,75201,2026-12-01,15000,700.00\n"
    )
    from openfavr.paths import resolve_demo_dir

    demo_csv = (resolve_demo_dir() / "roster.csv").read_text(encoding="utf-8")
    for label, csv_in in (("dec1", dec1_csv), ("demo6", demo_csv)):
        payload = {"mode": "flat_allowance", "csv_text": csv_in}
        api_res = client.post("/api/xray/analyze", json=payload).json()
        wb_resp = client.post("/api/xray/workbook.xlsx", json=payload)
        assert wb_resp.status_code == 200
        xlsx_path = tmp_path / f"xray_{label}.xlsx"
        xlsx_path.write_bytes(wb_resp.content)
        if label == "dec1":
            assert Decimal(api_res["driver_rows"][0]["current_annual_reimbursement"]) == Decimal("700.00")
            assert Decimal(api_res["driver_rows"][0]["current_employer_total_cost"]) == Decimal("753.55")
            assert int(api_res["driver_rows"][0]["annual_miles"]) == 1250
        if win32com is not None:
            excel = win32com.client.DispatchEx("Excel.Application")
            excel.Visible = False
            excel.DisplayAlerts = False
            try:
                book = excel.Workbooks.Open(str(xlsx_path.resolve()))
                book.Application.CalculateFullRebuild()
                s_drv = book.Worksheets("Driver Schedule")
                s_exec = book.Worksheets("Executive Summary")
                for idx, row in enumerate(api_res["driver_rows"], start=2):
                    assert q_cent(Decimal(str(s_drv.Range(f"G{idx}").Value))) == Decimal(row["current_annual_reimbursement"])
                    assert q_cent(Decimal(str(s_drv.Range(f"H{idx}").Value))) == Decimal(row["current_employer_total_cost"])
                    assert q_cent(Decimal(str(s_drv.Range(f"K{idx}").Value))) == Decimal(row["openfavr_annual_payout"])
                    assert q_cent(Decimal(str(s_drv.Range(f"S{idx}").Value))) == Decimal(row["proposed_employer_fica"])
                    assert q_cent(Decimal(str(s_drv.Range(f"T{idx}").Value))) == Decimal(row["proposed_employee_net"])
                assert q_cent(Decimal(str(s_exec.Range("B13").Value))) == Decimal(api_res["summary"]["annual_employer_cash_savings"])
                assert q_cent(Decimal(str(s_exec.Range("B15").Value))) == Decimal(api_res["summary"]["annual_employee_take_home_gain"])
                book.Close(SaveChanges=False)
            finally:
                excel.Quit()


def _parse_trailing_json(text: str) -> dict[str, Any]:
    idx = text.index("{")
    return json.loads(text[idx:])


def test_fix_4_wheel_migrations_packaging_and_credential_redaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fix #4 (Rung 1): pyproject bundles Alembic migrations, works outside checkout, and redacts raw/encoded passwords."""
    pyproj_path = REPO_ROOT / "pyproject.toml"
    if pyproj_path.exists():
        pyproj = pyproj_path.read_text(encoding="utf-8")
        assert "migrations/versions" in pyproj
        assert "alembic.ini" in pyproj
    ini_path, mig_dir = db_mod._resolve_alembic_paths()
    assert ini_path.is_file() and (mig_dir / "versions" / "0005_v100_merkle_tsa_anchors.py").is_file()

    raw_secret = "Dispos@ble!Pass#99"
    enc_secret = "Dispos%40ble%21Pass%2399"
    bad_dsn = f"postgresql://openfavr_user:{enc_secret}@127.0.0.1:59998/bad_db"
    redacted = db_mod.redact_credentials_from_text(f"Connection failed for {bad_dsn} with {raw_secret}", bad_dsn)
    assert raw_secret not in redacted
    assert enc_secret not in redacted

    runner = CliRunner()
    db_file = tmp_path / "fresh_mig.sqlite"
    upg_db = tmp_path / "upgrade_mig.sqlite"
    with runner.isolated_filesystem(temp_dir=str(tmp_path)):
        # 1. Fresh DB migrate to head -> queries actual alembic_version table
        res_ok = runner.invoke(cli_main, ["deploy", "migrate", "--db", str(db_file)])
        assert res_ok.exit_code == 0, res_ok.output
        payload = _parse_trailing_json(res_ok.output)
        assert payload["current_revision"] == "0005_v100_merkle_tsa_anchors"
        assert db_mod.get_alembic_current_revision(db_file) == "0005_v100_merkle_tsa_anchors"

        # 2. Second idempotent run at head
        res_again = runner.invoke(cli_main, ["deploy", "migrate", "--db", str(db_file)])
        assert res_again.exit_code == 0, res_again.output
        assert _parse_trailing_json(res_again.output)["current_revision"] == "0005_v100_merkle_tsa_anchors"

        # 3. Upgrade from supported prior revision (0003) containing rows -> existing rows survive at 0005
        res_0003 = runner.invoke(
            cli_main, ["deploy", "migrate", "--db", str(upg_db), "--revision", "0003_v031_policy_holds"]
        )
        assert res_0003.exit_code == 0, res_0003.output
        assert _parse_trailing_json(res_0003.output)["current_revision"] == "0003_v031_policy_holds"
        with db_mod.open_db_connection(upg_db) as conn:
            conn.execute(
                "INSERT INTO users (user_id, email, role, created_at_utc) VALUES (?, ?, ?, ?)",
                ("U_KEEP", "keep@test.com", "admin", "2026-01-01T00:00:00Z"),
            )
        res_upg = runner.invoke(cli_main, ["deploy", "migrate", "--db", str(upg_db)])
        assert res_upg.exit_code == 0, res_upg.output
        assert _parse_trailing_json(res_upg.output)["current_revision"] == "0005_v100_merkle_tsa_anchors"
        with db_mod.open_db_connection(upg_db) as conn:
            kept = conn.execute("SELECT email FROM users WHERE user_id = ?", ("U_KEEP",)).fetchone()
            assert kept is not None and kept["email"] == "keep@test.com"

        # 4. Bad PostgreSQL DSN redacts both raw and URL-encoded passwords from stdout/stderr/exception
        res_fail = runner.invoke(cli_main, ["deploy", "migrate", "--db", bad_dsn])
        assert res_fail.exit_code == 1
        assert raw_secret not in res_fail.output
        assert enc_secret not in res_fail.output

        pg_url = os.environ.get("OPENFAVR_TEST_POSTGRES_URL", "").strip()
        if pg_url:
            res_pg = runner.invoke(cli_main, ["deploy", "migrate", "--db", pg_url])
            assert res_pg.exit_code == 0, res_pg.output
            assert db_mod.get_alembic_current_revision(pg_url) == "0005_v100_merkle_tsa_anchors"
            res_pg2 = runner.invoke(cli_main, ["deploy", "migrate", "--db", pg_url])
            assert res_pg2.exit_code == 0, res_pg2.output


def test_fix_5_worker_db_parity_heartbeat_retry_and_cli_switches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fix #5 (Finding #14 & Rung 2): Worker honors DATABASE_URL/OPENFAVR_PORTAL_DB, heartbeats during waiting, fast-retries after setup, and exposes T-5/TSA switches."""
    # 1. Both Compose files remove hardcoded SQLite --db override and wire DATABASE_URL + autonomous/TSA env
    for cname in ("docker-compose.yml", "docker-compose.prod.yml"):
        cpath = REPO_ROOT / cname
        if cpath.exists():
            txt = cpath.read_text(encoding="utf-8")
            assert '--db", "/data/state/openfavr_portal.sqlite"' not in txt
            assert "DATABASE_URL:" in txt
            assert "OPENFAVR_WORKER_AUTONOMOUS_PRECLOSE" in txt
            assert "OPENFAVR_WORKER_TSA_ANCHORING" in txt

    # 2. Pre-setup worker cycle emits fresh waiting_for_setup heartbeat and matches portal env DB
    portal_db = tmp_path / "shared_portal.sqlite"
    hb_file = tmp_path / "hb.json"
    monkeypatch.setenv("OPENFAVR_PORTAL_DB", str(portal_db))
    monkeypatch.setenv("OPENFAVR_WORKER_HEARTBEAT", str(hb_file))
    w_wait = run_worker_cycle(as_of_date=date(2026, 2, 24))
    assert w_wait["status"] == "waiting_for_setup"
    assert hb_file.exists()
    hb = json.loads(hb_file.read_text(encoding="utf-8"))
    assert hb["status"] == "waiting_for_setup" and float(hb["epoch"]) > 0

    # 3. CLI exposes scheduled pre-close & TSA flags and resolves env DB when --db omitted
    runner = CliRunner()
    res_help = runner.invoke(cli_main, ["worker", "--help"])
    assert res_help.exit_code == 0
    for opt in ("--enable-autonomous-preclose", "--enable-tsa-anchoring", "--tsa-url", "--bundle-out-dir", "--setup-retry-interval"):
        assert opt in res_help.output

    # 4. Simulate live setup while worker loop is running: cycle 1 waits, triggers setup, cycle 2 runs ok without restart
    loop_db = tmp_path / "loop_portal.sqlite"
    loop_hb = tmp_path / "loop_hb.json"
    monkeypatch.setenv("OPENFAVR_PORTAL_DB", str(loop_db))
    monkeypatch.setenv("OPENFAVR_WORKER_HEARTBEAT", str(loop_hb))
    cycle_calls = {"n": 0}
    real_sleep = os.sys.modules["time"].sleep

    def _fast_sleep_then_setup(_sec: float) -> None:
        cycle_calls["n"] += 1
        if cycle_calls["n"] == 1:
            lsvc = FavrPortalService(loop_db)
            lsvc.auth.create_user("ADM", "adm@test.com", "admin")
            ltok = _admin_bearer(lsvc)
            lsvc.setup_program_and_roster(
                ltok,
                "MAIN",
                FavrProgramConfig(program_name="Loop Transition", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026"),
                _make_employees(5),
            )

    monkeypatch.setattr("openfavr.worker.time.sleep", _fast_sleep_then_setup)
    loop_reports = run_worker_loop(interval_seconds=3600, max_cycles=2, setup_retry_seconds=1, as_of_date=date(2026, 2, 24))
    assert loop_reports[0]["status"] == "waiting_for_setup"
    assert loop_reports[1]["status"] == "ok"
    assert json.loads(loop_hb.read_text(encoding="utf-8"))["status"] == "ok"
    _ = real_sleep

    # 5. Complete setup + Jan close on shared_portal.sqlite, then run T-5 pre-close (2026-02-24) & TSA anchoring via CLI
    monkeypatch.setenv("OPENFAVR_PORTAL_DB", str(portal_db))
    monkeypatch.setenv("OPENFAVR_WORKER_HEARTBEAT", str(hb_file))
    svc = FavrPortalService(portal_db)
    svc.auth.create_user("ADM", "adm@test.com", "admin")
    tok = _admin_bearer(svc)
    prog = FavrProgramConfig(program_name="Worker Shared DB", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    emps = _make_employees(5)
    svc.setup_program_and_roster(tok, "MAIN", prog, emps)
    for idx, emp in enumerate(emps):
        vin = compute_vin_with_check_digit(f"1FA6P8CF0R5{idx + 80:06d}")
        pdf = generate_sample_dec_page_pdf(
            tmp_path / f"w_{emp.employee_id}.pdf", "Progressive", f"PW-{idx}", emp.name, vin, date(2026, 1, 1), date(2026, 12, 31)
        )
        svc.driver_onboard_section_606(
            tok, "MAIN", emp.employee_id, vin, "Toyota", "RAV4", 2025, Decimal("32000.00"), 10000, pdf, emp.name,
            submitted_date=date(2026, 1, 5), coverage_start_date=date(2026, 1, 1),
        )
        # Log Jan trips (so Jan closes cleanly), omit MAIN_E1 Feb trip so T-5 nudges on Feb 24
        svc.driver_log_single_trip(
            tok, "MAIN", emp.employee_id, date(2026, 1, 15), "HQ", "Site", "Sales", Decimal("450.00"), submitted_date=date(2026, 1, 16)
        )
        if emp.employee_id != "MAIN_E1":
            svc.driver_log_single_trip(
                tok, "MAIN", emp.employee_id, date(2026, 2, 15), "HQ", "Site", "Sales", Decimal("450.00"), submitted_date=date(2026, 2, 16)
            )
    svc.admin_close_month_and_export(tok, "MAIN", "2026-01", export_dir=tmp_path / "exports")

    bundle_base = tmp_path / "worker_bundles"
    res_cli = runner.invoke(
        cli_main,
        [
            "worker",
            "--once",
            "--as-of-date",
            "2026-02-24",
            "--enable-autonomous-preclose",
            "--enable-tsa-anchoring",
            "--bundle-out-dir",
            str(bundle_base),
        ],
    )
    assert res_cli.exit_code == 0, res_cli.output
    cli_payload = json.loads(res_cli.output)
    assert cli_payload["status"] == "ok"
    assert cli_payload["autonomous_preclose"] is not None
    assert len(cli_payload["autonomous_preclose"]["nudges"]) >= 1
    assert cli_payload["tsa_anchor"] is not None
    assert cli_payload["tsa_anchor"]["rfc3161_anchor"]["verified"] is True
    assert json.loads(hb_file.read_text(encoding="utf-8"))["status"] == "ok"

    # Repeat cycle -> driver nudges must deduplicate to 0
    res_cli_2 = runner.invoke(
        cli_main,
        [
            "worker",
            "--once",
            "--as-of-date",
            "2026-02-24",
            "--enable-autonomous-preclose",
            "--enable-tsa-anchoring",
            "--bundle-out-dir",
            str(bundle_base),
        ],
    )
    assert res_cli_2.exit_code == 0, res_cli_2.output
    cli_payload_2 = json.loads(res_cli_2.output)
    assert len(cli_payload_2["autonomous_preclose"]["nudges"]) == 0
    assert cli_payload_2["autonomous_preclose"]["nudges_deduped"] >= 1

    # Stale heartbeat must fail healthcheck
    stale_hb = tmp_path / "stale_hb.json"
    stale_hb.write_text(json.dumps({"status": "ok", "epoch": 1.0}), encoding="utf-8")
    import subprocess
    import sys

    hc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json, os, pathlib, time; p=pathlib.Path(os.environ['OPENFAVR_WORKER_HEARTBEAT']); d=json.loads(p.read_text()); assert d.get('status') in ('ok','waiting_for_setup','waiting_for_program') and (time.time()-float(d.get('epoch',0)))<7200",
        ],
        env={**os.environ, "OPENFAVR_WORKER_HEARTBEAT": str(stale_hb)},
        capture_output=True,
        text=True,
    )
    assert hc.returncode != 0


def test_fix_6_bundle_completeness_scope_immutable_publish_and_trust(tmp_path: Path) -> None:
    """Fix #6 (Rung 3): Pre-TSA completeness & scope guards, non-destructive atomic publishing, and explicit issuer trust."""
    svc = FavrPortalService(tmp_path / "rung3_hardened.sqlite")
    svc.auth.create_user("ADM", "adm@test.com", "admin")
    tok = _admin_bearer(svc)
    prog = FavrProgramConfig(program_name="Rung3 Hardened", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    emps = _make_employees(5)
    svc.setup_program_and_roster(tok, "MAIN", prog, emps)
    for idx, emp in enumerate(emps):
        vin = compute_vin_with_check_digit(f"1FA6P8CF0R5{idx + 70:06d}")
        pdf = generate_sample_dec_page_pdf(
            tmp_path / f"d_{emp.employee_id}.pdf", "Progressive", f"P-{idx}", emp.name, vin, date(2026, 1, 1), date(2026, 12, 31)
        )
        svc.driver_onboard_section_606(tok, "MAIN", emp.employee_id, vin, "Toyota", "RAV4", 2025, Decimal("32000.00"), 10000, pdf, emp.name, submitted_date=date(2026, 1, 5), coverage_start_date=date(2026, 1, 1))
        for mo in (1, 2):
            svc.driver_log_single_trip(tok, "MAIN", emp.employee_id, date(2026, mo, 15), "HQ", "Site", "Sales", Decimal("450.00"), submitted_date=date(2026, mo, 16))

    exports_dir = tmp_path / "exports"
    svc.admin_close_month_and_export(tok, "MAIN", "2026-01", export_dir=exports_dir)
    svc.admin_close_month_and_export(tok, "MAIN", "2026-02", export_dir=exports_dir)
    feb_plan = next(a for a in svc.ledger.list_export_artifacts() if a["period_ym"] == "2026-02" and a["artifact_type"] == "plan_pdf")
    feb_plan_path = Path(feb_plan["file_path"])
    feb_plan_bytes = feb_plan_path.read_bytes()

    tsa = LocalTsaAuthority.generate("Trusted CA TSA")

    # 1. Remove February Plan PDF before export -> MUST FAIL before requesting TSA anchor
    feb_plan_path.unlink()
    with pytest.raises(FileNotFoundError):
        export_self_proving_bundle(svc, tok, program_id="MAIN", tax_year=2026, output_dir=tmp_path / "b_missing", local_tsa=tsa)
    assert svc.ledger.list_merkle_anchors() == []

    # 2. Corrupt file digest before export -> MUST FAIL
    feb_plan_path.write_bytes(b"corrupted pdf bytes")
    with pytest.raises(ValueError, match="SHA-256"):
        export_self_proving_bundle(svc, tok, program_id="MAIN", tax_year=2026, output_dir=tmp_path / "b_digest", local_tsa=tsa)
    assert svc.ledger.list_merkle_anchors() == []

    # Restore exact February Plan PDF
    feb_plan_path.write_bytes(feb_plan_bytes)

    # 2b. Missing registry entry in export_artifacts -> MUST FAIL before requesting TSA anchor
    with svc.ledger._connect() as conn:
        conn.execute("DELETE FROM export_artifacts WHERE artifact_id = ?", (feb_plan["artifact_id"],))
    with pytest.raises(ValueError, match="Missing registered"):
        export_self_proving_bundle(svc, tok, program_id="MAIN", tax_year=2026, output_dir=tmp_path / "b_unreg", local_tsa=tsa)
    assert svc.ledger.list_merkle_anchors() == []
    # Re-register February Plan PDF
    with svc.ledger._connect() as conn:
        conn.execute(
            """
            INSERT INTO export_artifacts
            (artifact_id, period_ym, artifact_type, employee_id, filename, file_path, media_type, sha256, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(feb_plan["artifact_id"]),
                str(feb_plan["period_ym"]),
                str(feb_plan["artifact_type"]),
                feb_plan.get("employee_id"),
                str(feb_plan["filename"]),
                str(feb_plan["file_path"]),
                str(feb_plan["media_type"]),
                str(feb_plan["sha256"]),
                str(feb_plan["created_at"]),
            ),
        )

    # 3. Empty tax year (2025 with zero 2025 closes) MUST fail & never export 2026 artifacts
    with pytest.raises(ValueError, match="No sealed period closes"):
        export_self_proving_bundle(svc, tok, program_id="MAIN", tax_year=2025, output_dir=tmp_path / "b_2025", local_tsa=tsa)

    # Wrong program ID on single-program close must fail
    with pytest.raises(ValueError, match="No sealed period closes"):
        export_self_proving_bundle(svc, tok, program_id="OTHER", tax_year=2026, output_dir=tmp_path / "b_other", local_tsa=tsa)

    # 4. Successful export publishes to immutable directory; failed 503 second export preserves first untouched; retry & overlapping parallel exports both publish cleanly
    base_bundles = tmp_path / "bundles"
    res_1 = export_self_proving_bundle(svc, tok, program_id="MAIN", tax_year=2026, output_dir=base_bundles, local_tsa=tsa)
    b1_dir = Path(res_1["bundle_dir"])
    tsr_sha_before = hashlib.sha256((b1_dir / "anchor.tsr").read_bytes()).hexdigest()

    def _fail_503(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="TSA Unavailable")

    with pytest.raises(httpx.HTTPStatusError):
        export_self_proving_bundle(
            svc,
            tok,
            program_id="MAIN",
            tax_year=2026,
            output_dir=base_bundles,
            tsa_url="https://tsa.example.test/tsr",
            transport=httpx.MockTransport(_fail_503),
        )
    assert hashlib.sha256((b1_dir / "anchor.tsr").read_bytes()).hexdigest() == tsr_sha_before
    # Retry succeeds and publishes distinct immutable archive
    res_retry = export_self_proving_bundle(svc, tok, program_id="MAIN", tax_year=2026, output_dir=base_bundles, local_tsa=tsa)
    assert Path(res_retry["bundle_dir"]) != b1_dir
    assert verify_self_proving_bundle(b1_dir, trusted_tsa_cert_pem=tsa.cert_pem)["verified"] is True
    assert verify_self_proving_bundle(Path(res_retry["bundle_dir"]), trusted_tsa_cert_pem=tsa.cert_pem)["verified"] is True

    # Two overlapping concurrent exports to same output_dir both succeed cleanly
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_a = pool.submit(export_self_proving_bundle, svc, tok, program_id="MAIN", tax_year=2026, output_dir=base_bundles, local_tsa=tsa)
        f_b = pool.submit(export_self_proving_bundle, svc, tok, program_id="MAIN", tax_year=2026, output_dir=base_bundles, local_tsa=tsa)
        res_a, res_b = f_a.result(), f_b.result()
    assert Path(res_a["bundle_dir"]) != Path(res_b["bundle_dir"])
    assert verify_self_proving_bundle(Path(res_a["bundle_dir"]), trusted_tsa_cert_pem=tsa.cert_pem)["verified"] is True
    assert verify_self_proving_bundle(Path(res_b["bundle_dir"]), trusted_tsa_cert_pem=tsa.cert_pem)["verified"] is True

    # 5. Offline scope mismatch fails; CA bundle & explicit trust vs self-asserted vs mismatched pin
    v_pinned = verify_self_proving_bundle(b1_dir, trusted_tsa_cert_pem=tsa.cert_pem)
    assert v_pinned["verified"] is True
    assert v_pinned["completeness_status"] == "complete"
    assert v_pinned["bundle_integrity_verified"] is True
    assert v_pinned["tsa_trust_status"] == "pinned_cert_verified"

    v_ca = verify_self_proving_bundle(b1_dir, ca_bundle_pem=tsa.cert_pem)
    assert v_ca["verified"] is True
    assert v_ca["tsa_trust_status"] == "ca_bundle_verified"

    runner = CliRunner()
    ca_file = tmp_path / "trusted_ca.pem"
    ca_file.write_text(tsa.cert_pem, encoding="ascii")
    r_ca_cli = runner.invoke(cli_main, ["verify-bundle", str(b1_dir), "--ca-bundle", str(ca_file)])
    assert r_ca_cli.exit_code == 0, r_ca_cli.output
    assert json.loads(r_ca_cli.output)["tsa_trust_status"] == "ca_bundle_verified"

    v_self = verify_self_proving_bundle(b1_dir)
    assert v_self["verified"] is True
    assert v_self["tsa_trust_status"] == "self_asserted_bundled_cert"
    assert v_self["tsa_trust_warning"] != ""

    wrong_tsa = LocalTsaAuthority.generate("Untrusted CA TSA")
    v_wrong_ca = verify_self_proving_bundle(b1_dir, ca_bundle_pem=wrong_tsa.cert_pem)
    assert v_wrong_ca["verified"] is False
    assert v_wrong_ca["bundle_integrity_verified"] is True
    assert v_wrong_ca["tsa_trust_status"] == "untrusted_or_invalid"

    assert verify_self_proving_bundle(b1_dir, expected_tax_year=2025)["verified"] is False
    assert verify_self_proving_bundle(b1_dir, expected_program_id="OTHER")["verified"] is False

    # 6. Mixed 2 years + ALL employer-wide shared close isolation (on fresh mixed-year DB)
    svc_mix = FavrPortalService(tmp_path / "mixed_years.sqlite")
    svc_mix.auth.create_user("ADM", "adm@test.com", "admin")
    tok_mix = _admin_bearer(svc_mix)
    p25_close_dir = tmp_path / "exports_2025"
    w_prog = FavrProgramConfig(program_name="West Mixed", tax_year=2025, standard_vehicle_id="toyota_rav4_le_2026")
    e_prog = FavrProgramConfig(program_name="East Mixed", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    w_emps = _make_employees(3, prefix="WEST", hire_date=date(2025, 1, 1))
    e_emps = _make_employees(2, prefix="EAST", hire_date=date(2026, 1, 1))
    svc_mix.setup_program_and_roster(tok_mix, "WEST", w_prog, w_emps)
    svc_mix.setup_program_and_roster(tok_mix, "EAST", e_prog, e_emps)
    for idx, emp in enumerate(w_emps):
        wvin = compute_vin_with_check_digit(f"1FA6P8CF0P5{idx + 90:06d}")
        wpdf = generate_sample_dec_page_pdf(tmp_path / f"w25_{emp.employee_id}.pdf", "Progressive", f"PW25-{idx}", emp.name, wvin, date(2025, 1, 1), date(2026, 12, 31))
        svc_mix.driver_onboard_section_606(tok_mix, "WEST", emp.employee_id, wvin, "Toyota", "RAV4", 2024, Decimal("31000.00"), 10000, wpdf, emp.name, submitted_date=date(2025, 1, 5), coverage_start_date=date(2025, 1, 1))
        svc_mix.driver_log_single_trip(tok_mix, "WEST", emp.employee_id, date(2025, 1, 15), "HQ", "Site", "Sales", Decimal("450.00"), submitted_date=date(2025, 1, 16))
        svc_mix.driver_log_single_trip(tok_mix, "WEST", emp.employee_id, date(2026, 1, 15), "HQ", "Site", "Sales", Decimal("450.00"), submitted_date=date(2026, 1, 16))
    for idx, emp in enumerate(e_emps):
        evin = compute_vin_with_check_digit(f"1FA6P8CF0T5{idx + 95:06d}")
        epdf = generate_sample_dec_page_pdf(tmp_path / f"e26_{emp.employee_id}.pdf", "Progressive", f"PE26-{idx}", emp.name, evin, date(2026, 1, 1), date(2026, 12, 31))
        svc_mix.driver_onboard_section_606(tok_mix, "EAST", emp.employee_id, evin, "Toyota", "RAV4", 2025, Decimal("32000.00"), 10000, epdf, emp.name, submitted_date=date(2026, 1, 5), coverage_start_date=date(2026, 1, 1))
        svc_mix.driver_log_single_trip(tok_mix, "EAST", emp.employee_id, date(2026, 1, 15), "HQ", "Site", "Sales", Decimal("450.00"), submitted_date=date(2026, 1, 16))
    # Shared ALL close in 2025-01 and 2026-01 -> export 2025 for WEST contains ONLY 2025-01 (zero 2026 leakage)
    svc_mix.admin_close_month_and_export(tok_mix, "ALL", "2025-01", export_dir=p25_close_dir)
    svc_mix.admin_close_month_and_export(tok_mix, "ALL", "2026-01", export_dir=tmp_path / "exports_mix_2026")
    res_25 = export_self_proving_bundle(svc_mix, tok_mix, program_id="WEST", tax_year=2025, output_dir=base_bundles, local_tsa=tsa)
    assert res_25["scope_type"] == "employer_wide_shared"
    b25_dir = Path(res_25["bundle_dir"])
    closes_25 = json.loads((b25_dir / "period_closes.json").read_text(encoding="utf-8"))
    assert [c["period_ym"] for c in closes_25] == ["2025-01"]
    assert verify_self_proving_bundle(b25_dir, trusted_tsa_cert_pem=tsa.cert_pem, expected_tax_year=2025, expected_program_id="WEST")["verified"] is True
    assert verify_self_proving_bundle(b25_dir, trusted_tsa_cert_pem=tsa.cert_pem, expected_tax_year=2026)["verified"] is False
    assert verify_self_proving_bundle(b25_dir, trusted_tsa_cert_pem=tsa.cert_pem, expected_program_id="UNRELATED")["verified"] is False

    # 7. Legacy v1.0.0 bundle (without expected_inventory.json) classifies cleanly as legacy_no_inventory
    import shutil
    from openfavr.merkle_tsa import build_merkle_tree

    legacy_dir = tmp_path / "legacy_v100_bundle"
    shutil.copytree(b1_dir, legacy_dir)
    (legacy_dir / "expected_inventory.json").unlink()
    leg_manifest = json.loads((legacy_dir / "bundle_manifest.json").read_text(encoding="utf-8"))
    leg_manifest["file_sha256"].pop("expected_inventory.json", None)
    leg_manifest["schema_version"] = "openfavr-self-proving-1.0"
    leg_manifest_bytes = (json.dumps(leg_manifest, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8")
    (legacy_dir / "bundle_manifest.json").write_bytes(leg_manifest_bytes)
    leg_leaves = [("bundle_manifest.json", leg_manifest_bytes)] + [
        (rel, (legacy_dir / rel).read_bytes()) for rel in sorted(leg_manifest["file_sha256"])
    ] + [
        (f"audit_event:{int(ev['seq_id']):08d}", (json.dumps(ev, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8"))
        for ev in json.loads((legacy_dir / "audit_events.json").read_text(encoding="utf-8"))
    ]
    leg_tree = build_merkle_tree(leg_leaves)
    (legacy_dir / "merkle_proof.json").write_text(json.dumps(leg_tree, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    from openfavr.merkle_tsa import request_rfc3161_timestamp

    leg_tsa = request_rfc3161_timestamp(leg_tree["root_hex"], local_tsa=tsa)
    (legacy_dir / "anchor.tsq").write_bytes(base64.b64decode(leg_tsa["tsq_b64"]))
    (legacy_dir / "anchor.tsr").write_bytes(base64.b64decode(leg_tsa["tsr_b64"]))
    (legacy_dir / "tsa_cert.pem").write_text(str(leg_tsa["tsa_cert_pem"]), encoding="ascii")
    leg_anchor = json.loads((legacy_dir / "rfc3161_anchor.json").read_text(encoding="utf-8"))
    leg_anchor["merkle_root_sha256"] = leg_tsa["merkle_root_sha256"]
    leg_anchor["nonce"] = leg_tsa["nonce"]
    (legacy_dir / "rfc3161_anchor.json").write_text(json.dumps(leg_anchor, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    v_legacy = verify_self_proving_bundle(legacy_dir, trusted_tsa_cert_pem=tsa.cert_pem)
    assert v_legacy["verified"] is True
    assert v_legacy["completeness_status"] == "legacy_no_inventory"

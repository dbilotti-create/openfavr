"""Wave 4 & Release Acceptance Tests: #29, #31, #33, #36, #37 and RA #1-#4."""

from __future__ import annotations

import csv
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path

import pymupdf
import pytest
from fastapi import HTTPException

from openfavr.audit_pack import build_audit_pack
from openfavr.auth import AuthStore
from openfavr.backup import create_verified_backup, purge_expired_pii, restore_verified_backup
from openfavr.calculator import calculate_driver_rate, resolve_standard_auto
from openfavr.crypto import PiiVault
from openfavr.data_loader import SNAPSHOT_DATA_FILES, SnapshotStore
from openfavr.dec_page_parser import compute_vin_with_check_digit, generate_sample_dec_page_pdf
from openfavr.excel_workbook import build_cfo_xray_workbook_bytes
from openfavr.ledger import FavrLedger
from openfavr.models import (
    Employee,
    FavrProgramConfig,
    Locality,
    MileageTrip,
    VehicleDeclaration,
    q_cent,
)
from openfavr.openratebook.state_pipeline import compile_state_serff_directory
from openfavr.openratebook.store import OpenRatebookStore
from openfavr.paths import resolve_demo_dir, resolve_snapshot_dir
from openfavr.pdf_renderer import render_plan_document_pdf
from openfavr.portal import FavrPortalService
from openfavr.web import (
    ClosePreviewRequest,
    PortalCloseMonthRequest,
    SetupBootstrapRequest,
    XrayAnalyzeRequest,
    api_portal_clocks,
    api_portal_setup,
    api_xray_workbook_xlsx,
    templates,
)
from openfavr.worker import run_worker_cycle
from openfavr.xray import run_shadow_xray

REPO_ROOT = Path(__file__).resolve().parents[1]
MAIN_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def _loc(city: str, state: str, zip_code: str) -> Locality:
    return Locality(city=city, state=state, zip_code=zip_code)


def test_29_atomic_setup_wizard_rollback(tmp_path: Path) -> None:
    """#29: Failed first-run setup leaves zero orphan admin/program rows and allows immediate retry."""
    db_path = tmp_path / "setup_atomic.sqlite"
    svc = FavrPortalService(db_path)
    assert svc.auth.needs_setup() is True

    with pytest.raises(HTTPException) as exc_info:
        api_portal_setup(
            SetupBootstrapRequest(
                admin_email="cfo@acme-test.com",
                admin_password="StrongPassword2026!",
                load_demo_fleet=False,
                roster_csv_text="bad_col_1,bad_col_2\nfoo,bar\n",
                db_path=str(db_path),
            )
        )
    assert exc_info.value.status_code == 400
    assert svc.auth.needs_setup() is True
    assert svc.auth.list_users() == []
    assert svc.ledger.list_program_ids() == []
    assert svc.auth.verify_audit_chain() == (True, 0)

    resp = api_portal_setup(
        SetupBootstrapRequest(
            admin_email="cfo@acme-test.com",
            admin_password="StrongPassword2026!",
            load_demo_fleet=True,
            db_path=str(db_path),
        )
    )
    assert resp.status_code == 200
    assert svc.auth.needs_setup() is False
    users = svc.auth.list_users()
    assert len(users) == 1
    assert users[0]["email"] == "cfo@acme-test.com"
    assert svc.ledger.list_program_ids() == ["MAIN"]
    chain_ok, count = svc.auth.verify_audit_chain()
    assert chain_ok is True
    assert count >= 3


def test_31_dynamic_clock_date_and_server_playbook(tmp_path: Path) -> None:
    """#31: Clocks default to today instead of 2026-07-15 and setup resolves full server playbook policy."""
    portal_html = (REPO_ROOT / "src" / "openfavr" / "templates" / "portal.html").read_text(encoding="utf-8")
    assert "2026-07-15" not in portal_html
    assert 'id="clockAsOfDate"' in portal_html

    db_path = tmp_path / "playbook_clocks.sqlite"
    svc = FavrPortalService(db_path)
    res = svc.bootstrap_initial_admin_and_program(
        admin_email="cfo@playbook.local",
        admin_password="StrongPassword2026!",
        playbook_id="field_service_pickup",
        load_demo_fleet=True,
    )
    prog = svc.ledger.get_program("MAIN")
    assert prog.standard_vehicle_id == "ford_f150_xl_2026"
    assert prog.retention_years == 5
    assert prog.projected_annual_business_miles == 20000
    assert prog.projected_total_annual_miles == 24000
    assert prog.payment_cadence == "biweekly"
    assert prog.required_insurance_limits == "100/300/100"

    clock_res = api_portal_clocks(
        program_id="MAIN",
        as_of_date=None,
        db_path=str(db_path),
        authorization=f"Bearer {res['session_token']}",
    )
    assert clock_res["report"]["as_of_date"] == date.today().isoformat()


def test_33_pdf_word_wrap_and_xray_error_guards(tmp_path: Path) -> None:
    """#33: Long plan clauses wrap cleanly without 105-char truncation, and X-Ray guards error downloads."""
    prog = FavrProgramConfig(
        program_name="Long Clause Plan",
        tax_year=2026,
        standard_vehicle_id="toyota_rav4_le_2026",
    )
    clause = (
        "Section 6.02(6) Substantiation Covenant: Any covered employee whose documented business mileage falls "
        "below the statutory five thousand annual minimum must undergo year-end wage reclassification across "
        "all fixed payments unless extraordinary involuntary separation rules explicitly apply under IRS Rev. Proc. 2019-46."
    )
    assert len(clause) > 200
    out_pdf = tmp_path / "wrapped_plan.pdf"
    render_plan_document_pdf(prog, f"# Accountable Plan\n{clause}\n", out_pdf)

    doc = pymupdf.open(str(out_pdf))
    extracted = " ".join(" ".join(page.get_text() for page in doc).split())
    doc.close()
    assert "extraordinary involuntary separation rules explicitly apply under IRS Rev. Proc. 2019-46." in extracted

    xray_html = (REPO_ROOT / "src" / "openfavr" / "templates" / "xray.html").read_text(encoding="utf-8")
    assert "!resp.ok" in xray_html
    assert 'id="xrayError"' in xray_html
    assert "application/pdf" in xray_html
    assert "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" in xray_html

    with pytest.raises(HTTPException) as exc_info:
        api_xray_workbook_xlsx(XrayAnalyzeRequest(mode="flat_allowance", csv_text="employee_id,hire_date\nBAD,not-a-date\n"))
    assert exc_info.value.status_code == 400


def test_36_record_class_retention_and_lifecycle_termination(tmp_path: Path) -> None:
    """#36: Purge handles lifecycle terminations, preserves recent evidence, and redacts expired decls/trips."""
    db_path = tmp_path / "retention.sqlite"
    vault = PiiVault(PiiVault.generate_key())
    ledger = FavrLedger(db_path, pii_vault=vault)
    auth = AuthStore(db_path)

    emp_direct = Employee(
        employee_id="OLD_DIRECT",
        name="Departed Direct",
        residence=_loc("San Francisco", "CA", "94107"),
        driving_territory=_loc("San Francisco", "CA", "94107"),
        hire_date=date(2016, 1, 1),
        termination_date=date(2018, 5, 1),
    )
    emp_event = Employee(
        employee_id="OLD_EVENT",
        name="Departed EventOnly",
        residence=_loc("Oakland", "CA", "94607"),
        driving_territory=_loc("Oakland", "CA", "94607"),
        hire_date=date(2016, 1, 1),
        termination_date=None,
    )
    emp_rehire = Employee(
        employee_id="REHIRED",
        name="Active Rehired",
        residence=_loc("Dallas", "TX", "75201"),
        driving_territory=_loc("Dallas", "TX", "75201"),
        hire_date=date(2016, 1, 1),
        termination_date=None,
    )
    for e in (emp_direct, emp_event, emp_rehire):
        ledger.upsert_employee(e)
    ledger.record_event("EV-TERM", "OLD_EVENT", date(2018, 6, 1), "termination", {"reason": "voluntary"})
    ledger.record_event("EV-T1", "REHIRED", date(2018, 1, 1), "termination", {"reason": "gap"})
    ledger.record_event("EV-R1", "REHIRED", date(2020, 2, 1), "rehire", {"reason": "returned"})

    vin_old = compute_vin_with_check_digit("1HGBH41J0MN109186")
    vin_new = compute_vin_with_check_digit("5YJ3E1EA0NF000101")
    old_decl = VehicleDeclaration(
        employee_id="OLD_DIRECT",
        declaration_type="initial",
        submitted_date=date(2018, 2, 1),
        coverage_start_date=date(2018, 2, 1),
        make="Toyota",
        model="RAV4",
        model_year=2018,
        vin=vin_old,
        purchase_or_cap_cost=Decimal("28000.00"),
        insurance_limits_verified=True,
        policy_expiration_date=date(2018, 12, 31),
        odometer_reading=12000,
        no_prohibited_depreciation_attested=True,
        signer_name="Departed Direct",
    )
    recent_decl = old_decl.model_copy(
        update={
            "submitted_date": date(2025, 1, 15),
            "coverage_start_date": date(2025, 1, 15),
            "policy_expiration_date": date(2026, 12, 31),
            "vin": vin_new,
        }
    )
    ledger.record_declaration("D-OLD", old_decl)
    ledger.record_declaration("D-RECENT", recent_decl)

    ledger.record_trips(
        [
            MileageTrip(
                trip_id="OLD_DIRECT:T-OLD",
                employee_id="OLD_DIRECT",
                trip_date=date(2018, 3, 10),
                submitted_date=date(2018, 3, 12),
                origin="Confidential Customer Site",
                destination="123 Main St",
                business_purpose="Client QBR",
                miles=Decimal("44.0"),
                classification="business",
            )
        ]
    )
    old_doc_id = "DOC-OLD"
    new_doc_id = "DOC-RECENT"
    ledger.store_document(old_doc_id, "OLD_DIRECT", "dec_page_pdf", b"%PDF-old")
    ledger.store_document(new_doc_id, "OLD_DIRECT", "late_tax_notice_pdf", b"%PDF-recent")
    with ledger._connect() as conn:
        conn.execute("UPDATE encrypted_documents SET created_at = '2018-05-15T00:00:00+00:00' WHERE doc_id = ?", (old_doc_id,))
        conn.execute("UPDATE encrypted_documents SET created_at = '2025-11-01T00:00:00+00:00' WHERE doc_id = ?", (new_doc_id,))

    res = purge_expired_pii(ledger, auth, date(2026, 12, 1), min_retention_years=7)
    assert set(res["purged_employee_ids"]) == {"OLD_DIRECT", "OLD_EVENT"}
    assert res["documents_deleted"] == 1
    assert res["documents_retained_recent"] == 1
    assert res["declarations_redacted"] == 1
    assert res["trips_redacted"] == 1

    with pytest.raises(KeyError):
        ledger.get_document(old_doc_id)
    assert ledger.get_document(new_doc_id)["content_bytes"] == b"%PDF-recent"

    emps_after = {e.employee_id: e for e in ledger.list_employees()}
    assert emps_after["OLD_DIRECT"].name == "[PURGED_OLD_DIRECT]"
    assert emps_after["OLD_EVENT"].name == "[PURGED_OLD_EVENT]"
    assert emps_after["REHIRED"].name == "Active Rehired"

    decls_after = sorted(ledger.list_declarations("OLD_DIRECT"), key=lambda d: d.submitted_date)
    assert decls_after[0].vin == "[PURGED]"
    assert decls_after[0].signer_name == "REDACTED"
    assert decls_after[1].vin == vin_new

    trips_after = ledger.list_trips(employee_id="OLD_DIRECT")
    assert trips_after[0].origin == "REDACTED"
    assert trips_after[0].destination == "REDACTED"
    assert trips_after[0].business_purpose == "REDACTED"
    assert trips_after[0].miles == Decimal("44.0")


def _sheet_cell_map(xlsx_bytes: bytes, sheet_path: str) -> dict[str, tuple[str | None, str | None]]:
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes), "r") as zf:
        root = ET.fromstring(zf.read(sheet_path))
    cells: dict[str, tuple[str | None, str | None]] = {}
    for c in root.iter(f"{MAIN_NS}c"):
        ref = c.attrib["r"]
        f_el = c.find(f"{MAIN_NS}f")
        v_el = c.find(f"{MAIN_NS}v")
        cells[ref] = (f_el.text if f_el is not None else None, v_el.text if v_el is not None else None)
    return cells


def _eval_row2_metrics(cells: dict[str, tuple[str | None, str | None]], assump: dict[str, tuple[str | None, str | None]], miles_val: float) -> dict[str, float]:
    """Deterministically evaluate Driver Schedule row 2 & Executive Summary formulas as miles_val changes."""
    assert cells["K2"][0] is not None and "F2" in cells["K2"][0]
    assert cells["L2"][0] is not None and "K2" in cells["L2"][0]
    assert cells["M2"][0] is not None and "T2" in cells["M2"][0]
    assert cells["S2"][0] is not None and "Assumptions!$B$4" in cells["S2"][0]
    assert cells["T2"][0] is not None and "Assumptions!$B$5" in cells["T2"][0]

    g2 = float(cells["G2"][1])
    h2 = float(cells["H2"][1])
    i2 = float(cells["I2"][1])
    j2 = float(cells["J2"][1])
    p2 = float(cells["P2"][1])
    q2 = float(cells["Q2"][1])
    r2 = float(cells["R2"][1])
    fica_rate = float(assump["B4"][1])
    tax_rate = float(assump["B5"][1])

    k2 = round(i2 * 12.0 * p2 + miles_val * j2, 2)
    s2 = round(k2 * q2 * fica_rate, 2)
    t2 = round(k2 * (1.0 - q2 * tax_rate), 2)
    l2 = round(h2 - (k2 + s2), 2)
    m2 = round(t2 - (g2 * (1.0 - r2 * tax_rate)), 2)
    return {"K2": k2, "L2": l2, "M2": m2, "S2": s2, "T2": t2}


def test_37_live_excel_driver_schedule_formulas(tmp_path: Path) -> None:
    """#37: Driver Schedule outputs use live formulas reacting dynamically to mileage edits."""
    store = SnapshotStore(resolve_snapshot_dir(), apply_bls_insurance_cpi=True)
    csv_text = (
        "employee_id,name,city,state,zip_code,hire_date,projected_annual_business_miles,current_monthly_allowance\n"
        "X1,One Driver,San Francisco,CA,94107,2026-01-01,2000,700.00\n"
    )
    report = run_shadow_xray(csv_text, mode="flat_allowance", store=store, allow_file_path=False)
    xlsx_bytes = build_cfo_xray_workbook_bytes(report)

    exec_cells = _sheet_cell_map(xlsx_bytes, "xl/worksheets/sheet1.xml")
    comp_cells = _sheet_cell_map(xlsx_bytes, "xl/worksheets/sheet2.xml")
    drv_cells = _sheet_cell_map(xlsx_bytes, "xl/worksheets/sheet3.xml")
    assump_cells = _sheet_cell_map(xlsx_bytes, "xl/worksheets/sheet5.xml")

    assert exec_cells["B12"][0] == "'Driver Schedule'!K3+'Driver Schedule'!S3"
    assert exec_cells["B13"][0] == "B11-B12"
    assert comp_cells["B2"][0] == "'Driver Schedule'!K3"
    assert comp_cells["C2"][0] == "'Driver Schedule'!S3"
    assert comp_cells["H2"][0] == "'Driver Schedule'!T3"

    base_miles = float(drv_cells["F2"][1])
    base = _eval_row2_metrics(drv_cells, assump_cells, base_miles)
    edited = _eval_row2_metrics(drv_cells, assump_cells, base_miles + 5000.0)
    assert edited["K2"] > base["K2"]
    assert edited["S2"] > base["S2"]
    assert edited["L2"] < base["L2"]
    assert edited["M2"] > base["M2"]


def test_release_acceptance_all_four_checks(tmp_path: Path) -> None:
    """Release Acceptance #1-#4: security/backup, full multi-profile reconciliation, wheel+UI+restore, sources."""
    # --- RA-1: Production secret/mailbox safety & verified backup restore ---
    compose_txt = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "openfavr-secret" not in compose_txt
    assert "127.0.0.1:8025:8025" in compose_txt

    # --- RA-2: Multi-profile hand-calculated payroll & year-end tax tie-out ---
    ra2_db = tmp_path / "ra2_payroll.sqlite"
    vault = PiiVault(PiiVault.generate_key())
    svc = FavrPortalService(ra2_db, pii_vault=vault)
    store = svc._store()
    svc.auth.create_user("U-ADM", "adm@ra2.local", "admin", password="StrongPassword2026!")
    tok, _ = svc.auth.authenticate_password("adm@ra2.local", "StrongPassword2026!")

    p_west = FavrProgramConfig(program_name="West SUV", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    p_east = FavrProgramConfig(program_name="East Sedan", tax_year=2026, standard_vehicle_id="honda_accord_lx_2026")

    emps_west = [
        Employee(employee_id="W1", name="West Cont 1", residence=_loc("San Francisco", "CA", "94107"), driving_territory=_loc("San Francisco", "CA", "94107"), hire_date=date(2025, 1, 1), projected_annual_business_miles=15000, program_id="WEST"),
        Employee(employee_id="W2", name="West Midyear Hire", residence=_loc("Dallas", "TX", "75201"), driving_territory=_loc("Dallas", "TX", "75201"), hire_date=date(2026, 4, 1), projected_annual_business_miles=12000, program_id="WEST"),
        Employee(employee_id="W3", name="West Term LowMi", residence=_loc("Austin", "TX", "78701"), driving_territory=_loc("Austin", "TX", "78701"), hire_date=date(2025, 1, 1), termination_date=date(2026, 6, 30), projected_annual_business_miles=15000, program_id="WEST"),
        Employee(employee_id="W4", name="West Control", residence=_loc("Miami", "FL", "33131"), driving_territory=_loc("Miami", "FL", "33131"), hire_date=date(2025, 1, 1), is_control_employee=True, projected_annual_business_miles=15000, program_id="WEST"),
        Employee(employee_id="W5", name="West Cont 2", residence=_loc("Phoenix", "AZ", "85004"), driving_territory=_loc("Phoenix", "AZ", "85004"), hire_date=date(2025, 1, 1), projected_annual_business_miles=15000, program_id="WEST"),
    ]
    emps_east = [
        Employee(employee_id="E1", name="East Cont 1", residence=_loc("Chicago", "IL", "60607"), driving_territory=_loc("Chicago", "IL", "60607"), hire_date=date(2025, 1, 1), projected_annual_business_miles=15000, program_id="EAST"),
        Employee(employee_id="E2", name="East Replacement", residence=_loc("Denver", "CO", "80202"), driving_territory=_loc("Denver", "CO", "80202"), hire_date=date(2026, 7, 1), projected_annual_business_miles=15000, program_id="EAST"),
        Employee(employee_id="E3", name="East Cont 2", residence=_loc("Columbus", "OH", "43215"), driving_territory=_loc("Columbus", "OH", "43215"), hire_date=date(2025, 1, 1), projected_annual_business_miles=15000, program_id="EAST"),
    ]
    svc.setup_program_and_roster(tok, "WEST", p_west, emps_west)
    svc.setup_program_and_roster(tok, "EAST", p_east, emps_east)

    # Record valid declarations & substantiated trips for Jan-Dec plus one >60-day late trip on W1
    all_emps = emps_west + emps_east
    for idx, emp in enumerate(all_emps):
        vin = compute_vin_with_check_digit(f"1HGBH41J0MN1091{idx:02d}")
        decl_sub = max(emp.hire_date, date(2026, 1, 1))
        decl_type = "annual" if emp.hire_date < date(2026, 1, 1) else "initial"
        svc.ledger.record_declaration(
            f"DEC-{emp.employee_id}",
            VehicleDeclaration(
                employee_id=emp.employee_id,
                declaration_type=decl_type,
                submitted_date=decl_sub,
                coverage_start_date=decl_sub,
                make="Toyota" if emp.program_id == "WEST" else "Honda",
                model="RAV4" if emp.program_id == "WEST" else "Accord",
                model_year=2026,
                vin=vin,
                purchase_or_cap_cost=Decimal("31500.00"),
                cost_as_new=Decimal("31500.00"),
                first_allowance_year=2026,
                first_year_standard_auto_cost=Decimal("31500.00"),
                insurance_limits_verified=True,
                policy_expiration_date=date(2027, 12, 31),
                odometer_reading=1000,
                no_prohibited_depreciation_attested=True,
                signer_name=emp.name,
            ),
        )

    trips: list[MileageTrip] = []
    for m in range(1, 13):
        for emp in all_emps:
            if m < emp.hire_date.month:
                continue
            if emp.termination_date and m > emp.termination_date.month:
                continue
            if emp.employee_id == "W3":
                legs = [(10, Decimal("100.0"))]
            elif emp.employee_id == "W4":
                legs = [(10, Decimal("550.0"))]
            else:
                legs = [(10, Decimal("550.0")), (20, Decimal("550.0"))]
            for leg_idx, (day_of_mo, mi) in enumerate(legs, start=1):
                trips.append(
                    MileageTrip(
                        trip_id=f"{emp.employee_id}:M{m:02d}L{leg_idx}",
                        employee_id=emp.employee_id,
                        trip_date=date(2026, m, day_of_mo),
                        submitted_date=date(2026, m, 22),
                        origin="Regional Office",
                        destination="Enterprise Client HQ",
                        business_purpose="Quarterly enterprise client site audit",
                        miles=mi,
                        classification="business",
                    )
                )
    # Late >60-day trip must NOT count toward W1 YTD miles
    trips.append(
        MileageTrip(
            trip_id="W1:LATE",
            employee_id="W1",
            trip_date=date(2026, 1, 5),
            submitted_date=date(2026, 4, 20),
            origin="Regional Office",
            destination="Enterprise Client HQ",
            business_purpose="Quarterly enterprise client site audit",
            miles=Decimal("400.0"),
            classification="business",
        )
    )
    svc.ledger.record_trips(trips)

    exp_dir = tmp_path / "ra2_exports"
    prev_jan = svc.preview_month_close(tok, "ALL", "2026-01", auto_heal_strict_state_floor=True)
    close_jan = svc.admin_close_month_and_export(
        tok,
        "ALL",
        "2026-01",
        export_dir=exp_dir,
        auto_heal_strict_state_floor=True,
        expected_seal_sha256=prev_jan["step3_projected_close"]["seal_sha256"],
    )
    assert close_jan["close"]["seal_sha256"] == prev_jan["step3_projected_close"]["seal_sha256"]
    for m in range(2, 13):
        svc.admin_close_month_and_export(tok, "ALL", f"2026-{m:02d}", export_dir=exp_dir, auto_heal_strict_state_floor=True)

    w2_rows = svc.ledger.annual_w2_summary(2026)
    by_eid = {r["employee_id"]: r for r in w2_rows}
    assert Decimal(by_eid["W4"]["annual_nontaxable_reimbursement"]) == Decimal("4900.50")
    assert Decimal(by_eid["W4"]["w2_box_12_code_l_nontaxable"]) == Decimal("4900.50")
    assert Decimal(by_eid["W4"]["taxable_noncompliant_excess"]) > Decimal("0.00")
    assert Decimal(by_eid["W3"]["taxable_noncompliant_excess"]) > Decimal("0.00")
    assert Decimal(by_eid["W1"]["total_substantiated_miles"]) == Decimal("13200.0")
    assert Decimal(by_eid["W1"]["w2_box_12_code_l_nontaxable"]) == Decimal("0.00")

    # --- RA-3: Wheel build + HTML templates + 2 mileage imports + worker + restart/restore ---
    wheel_dir = tmp_path / "ra3_wheel"
    wheel_dir.mkdir()
    proc = subprocess.run(
        [sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation", str(REPO_ROOT), "-w", str(wheel_dir)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.returncode == 0
    whl_path = next(wheel_dir.glob("openfavr-*.whl"))
    with zipfile.ZipFile(whl_path, "r") as zf:
        names = set(zf.namelist())
    for tmpl in ("index.html", "setup.html", "login.html", "portal.html", "xray.html", "dossier.html", "action.html"):
        assert f"openfavr/templates/{tmpl}" in names
        rendered = templates.get_template(tmpl).render({"employee_id": "EMP001", "action_token": "tok"})
        assert "<html" in rendered.lower()
    assert any("2026-q4-r2/epa_vehicles.json" in n for n in names)

    ra3_db = tmp_path / "ra3_live.sqlite"
    svc3 = FavrPortalService(ra3_db)
    b_res = svc3.bootstrap_initial_admin_and_program("cfo@ra3.local", "StrongPassword2026!", load_demo_fleet=True)
    tok3 = b_res["session_token"]
    csv1 = "employee_id,trip_date,submitted_date,origin,destination,business_purpose,miles,classification\nEMP001,2026-01-10,2026-01-12,A,B,Sales,10.0,business\n"
    csv2 = "employee_id,trip_date,submitted_date,origin,destination,business_purpose,miles,classification\nEMP001,2026-01-11,2026-01-12,C,D,Sales,20.0,business\n"
    svc3.driver_upload_mileage_csv(tok3, "MAIN", "EMP001", csv1)
    svc3.driver_upload_mileage_csv(tok3, "MAIN", "EMP001", csv2)
    emp1_trips = svc3.ledger.list_trips(2026, "EMP001")
    assert sum((t.miles for t in emp1_trips), Decimal("0.0")) == Decimal("30.0")

    worker_res = run_worker_cycle(ra3_db, as_of_date=date(2026, 2, 1))
    assert "alerts_critical" in worker_res

    exp3_a = tmp_path / "ra3_exp_a"
    c1 = svc3.admin_close_month_and_export(tok3, "ALL", "2026-01", export_dir=exp3_a)
    c2 = svc3.admin_close_month_and_export(tok3, "ALL", "2026-02", export_dir=exp3_a)

    bkp_dir = tmp_path / "ra3_backup"
    bkp = create_verified_backup(ra3_db, bkp_dir)
    assert Path(bkp["manifest_path"]).exists()
    fresh_db = tmp_path / "ra3_fresh_volume.sqlite"
    rest = restore_verified_backup(bkp_dir, fresh_db)
    assert rest["audit_chain_intact"] is True

    exp3_b = tmp_path / "ra3_exp_b"
    old_env = os.environ.get("OPENFAVR_EXPORT_DIR")
    os.environ["OPENFAVR_EXPORT_DIR"] = str(exp3_b)
    try:
        svc_restored = FavrPortalService(fresh_db)
        assert len(svc_restored.ledger.list_period_closes()) == 2
        rebuilt = svc_restored.regenerate_period_exports(tok3, "ALL", "2026-01", export_dir=exp3_b)
        assert any("2026-01" in aid for aid in rebuilt["artifact_ids"])
        art_map = {a["artifact_id"]: a for a in svc_restored.list_downloadable_artifacts(tok3)}
        target_aid = rebuilt["artifact_ids"][0]
        dl = svc_restored.download_artifact(tok3, target_aid)
        assert dl["sha256"] == art_map[target_aid]["sha256"]
        assert c1["close"]["seal_sha256"] and c2["close"]["seal_sha256"]
    finally:
        if old_env is None:
            os.environ.pop("OPENFAVR_EXPORT_DIR", None)
        else:
            os.environ["OPENFAVR_EXPORT_DIR"] = old_env

    # --- RA-4: Vehicle catalog, DOI/supersession provenance, 10-file manifest & rollback ---
    snap_dir = resolve_snapshot_dir()
    assert snap_dir.name == "2026-q4-r2"
    manifest = json.loads((snap_dir / "manifest.json").read_text(encoding="utf-8"))
    assert set(manifest["files"].keys()) == set(SNAPSHOT_DATA_FILES)
    snap_store = SnapshotStore(snap_dir)
    assert snap_store.vehicles["toyota_rav4_le_2026"].epa_combined_mpg == Decimal("42.0")
    assert snap_store.vehicles["toyota_rav4_le_fwd_2026"].epa_combined_mpg == Decimal("43.0")

    rb_db = tmp_path / "ra4_ratebook.sqlite"
    rb_store = OpenRatebookStore(rb_db)
    rb_store.upsert_cdi_survey_rows(
        [{"carrier": "NJ State DOI Guide", "zip_code": "07102", "vehicle_class": "compact_suv", "annual_premium": "3100.00"}],
        state="NJ",
    )
    q_nj = rb_store.lookup_zip("NJ", "07102", "compact_suv")
    assert q_nj is not None and q_nj.granularity == "doi_survey_zip"

    # Bad state compile raises before touching existing NJ row in rb_db
    bad_dir = tmp_path / "bad_nj"
    bad_dir.mkdir()
    (bad_dir / "broken.pdf").write_bytes(b"NOT A VALID PDF")
    with pytest.raises(Exception):
        compile_state_serff_directory("NJ", bad_dir, rb_db, write_db=True)
    assert rb_store.lookup_zip("NJ", "07102", "compact_suv") is not None

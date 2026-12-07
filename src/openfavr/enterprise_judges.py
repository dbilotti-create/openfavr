"""Outside Judges 12, 13 & 14: Phases 5-7 Workflows, Cost-Center ERP/Rollover & Backups/Retention."""

from __future__ import annotations

import csv
import hashlib
import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pymupdf
import yaml

from .auth import AuthError
from .backup import create_verified_backup, purge_expired_pii, restore_verified_backup
from .crypto import PiiVault
from .data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotStore
from .db import adapt_sql_for_postgres, open_sqlite_connection
from .dec_page_parser import (
    compute_vin_with_check_digit,
    generate_sample_dec_page_pdf,
    parse_insurance_dec_page_pdf,
)
from .exporters import (
    export_gl_journal_by_cost_center_csv,
    export_netsuite_journal_csv,
    export_quickbooks_iif,
    export_xero_manual_journal_csv,
)
from .models import Employee, FavrProgramConfig, Locality, q_cent
from .portal import FavrPortalService
from .rollover import execute_year_end_rollover
from .web import app


REPO_ROOT = Path(__file__).resolve().parents[2]


def run_enterprise_judges_12_13_14(work_dir: Path | str | None = None) -> dict[str, Any]:
    """Run Outside Judges 12 (Phase 5), 13 (Phase 6), and 14 (Phase 7)."""
    if work_dir is None:
        with tempfile.TemporaryDirectory(prefix="openfavr_ent_judges_") as tmp:
            return _run_in_dir(Path(tmp))
    return _run_in_dir(Path(work_dir))


def _make_blank_image_only_pdf() -> bytes:
    doc = pymupdf.open()
    doc.new_page(width=612, height=792)
    b = doc.tobytes()
    doc.close()
    return b


def _run_in_dir(root: Path) -> dict[str, Any]:
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR, apply_bls_insurance_cpi=True)

    # ==================================================================
    # Judge 12: Phase 5 Workflows, Review Queue, Lifecycle & RBAC Exports
    # ==================================================================
    p5_db = root / "phase5.sqlite"
    svc5 = FavrPortalService(p5_db)
    svc5.auth.create_user("ADM", "adm@co.com", "admin")
    svc5.auth.create_user("D1", "d1@co.com", "driver", employee_id="E101")
    svc5.auth.create_user("D2", "d2@co.com", "driver", employee_id="E102")
    adm5, _ = svc5.auth.exchange_magic_link(svc5.auth.issue_magic_link("adm@co.com"))
    d1_tok, _ = svc5.auth.exchange_magic_link(svc5.auth.issue_magic_link("d1@co.com"))
    d2_tok, _ = svc5.auth.exchange_magic_link(svc5.auth.issue_magic_link("d2@co.com"))

    roster_csv_txt = (
        "employee_id,name,residence_city,residence_state,residence_zip,hire_date,is_management,department,cost_center,program_id\n"
        "E101,Alice One,San Francisco,CA,94107,2026-01-01,false,Sales,CC-100,MAIN\n"
        "E102,Bob Two,Dallas,TX,75201,2026-01-01,false,Sales,CC-100,MAIN\n"
        "E103,Carol Three,Denver,CO,80202,2026-01-01,false,FieldOps,CC-200,MAIN\n"
        "E104,Dan Four,Chicago,IL,60607,2026-01-01,false,FieldOps,CC-200,MAIN\n"
        "E105,Eve Five,Miami,FL,33131,2026-01-01,true,Exec,CC-900,MAIN\n"
    )
    prog5 = FavrProgramConfig(program_name="Phase5 Ops", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    imp_res = svc5.admin_import_roster_csv(adm5, "MAIN", prog5, roster_csv_txt)

    # Blank/scanned PDF lands in human review queue; OCR callback extracts full policy when provided
    blank_pdf = _make_blank_image_only_pdf()
    ocr_ext = parse_insurance_dec_page_pdf(
        blank_pdf,
        as_of_date=date(2026, 1, 10),
        ocr_callback=lambda b: (
            f"Carrier: GEICO\nPolicy Number: OCR-11\nEffective Date: 2026-01-01\n"
            f"Expiration Date: 2026-12-31\nVIN: {compute_vin_with_check_digit('1FA6P8CF0H5300101')}\n"
            f"Liability Limits: 100/300/50\nComprehensive Deductible: $500\nCollision Deductible: $500\n"
        ),
    )

    vin1 = compute_vin_with_check_digit("1FA6P8CF0H5300101")
    onb1 = svc5.driver_onboard_section_606(
        d1_tok, "MAIN", "E101", vin1, "Toyota", "RAV4", 2026, Decimal("31500.00"), 1000,
        blank_pdf, "Alice One", submitted_date=date(2026, 1, 10), coverage_start_date=date(2026, 1, 1),
    )
    q_before = svc5.admin_list_review_queue(adm5)
    rev1 = svc5.admin_review_declaration(adm5, onb1["decl_id"], approve=True, reviewer_note="Verified scanned card")
    q_after = svc5.admin_list_review_queue(adm5)

    for i in range(2, 6):
        eid = f"E10{i}"
        vi = compute_vin_with_check_digit(f"1FA6P8CF0H530010{i}")
        dp = generate_sample_dec_page_pdf(None, "CSAA", f"P-{eid}", eid, vi, date(2026, 1, 1), date(2026, 12, 31))
        svc5.driver_onboard_section_606(
            adm5, "MAIN", eid, vi, "Toyota", "RAV4", 2026, Decimal("31500.00"), 1000,
            dp, eid, submitted_date=date(2026, 1, 10), coverage_start_date=date(2026, 1, 1),
        )

    trip_res = svc5.driver_log_single_trip(
        d1_tok, "MAIN", "E101", date(2026, 1, 15), "SF HQ", "Sacramento", "Quarterly client review",
        Decimal("92.50"), submitted_date=date(2026, 1, 16),
    )
    move_res = svc5.admin_record_lifecycle_event(
        adm5,
        employee_id="E102",
        effective_date=date(2026, 1, 20),
        event_type="locality_move",
        payload={"residence": {"city": "Houston", "state": "TX", "zip_code": "77002"}},
    )
    close5 = svc5.admin_close_month_and_export(adm5, "MAIN", "2026-01", root / "p5_exports", store_override=store)
    admin_arts = svc5.list_downloadable_artifacts(adm5)
    gusto_art_id = [a["artifact_id"] for a in admin_arts if a["artifact_type"] == "gusto_csv"][0]
    dl_gusto = svc5.download_artifact(adm5, gusto_art_id)

    driver_blocked_from_company_csv = False
    try:
        svc5.download_artifact(d1_tok, gusto_art_id)
    except AuthError as exc:
        driver_blocked_from_company_csv = exc.status_code == 403

    j12_ok = (
        imp_res["employee_count"] == 5
        and ocr_ext.meets_program_limits is True
        and len(q_before["pending_declarations"]) == 1
        and rev1["status"] == "approved"
        and len(q_after["pending_declarations"]) == 0
        and trip_res["accepted"] is True
        and move_res["event_type"] == "locality_move"
        and close5["close"]["plan_compliant"] is True
        and len(close5["artifact_ids"]) == 5
        and b"E101" in dl_gusto["content_bytes"]
        and driver_blocked_from_company_csv
    )

    # ==================================================================
    # Judge 13: Phase 6 Multi-Profile, Prior-Period Adjustment, ERP & Rollover
    # ==================================================================
    p6_db = root / "phase6.sqlite"
    svc6 = FavrPortalService(p6_db)
    svc6.auth.create_user("ADM6", "cfo6@co.com", "admin")
    svc6.auth.create_user("D6", "d6@co.com", "driver", employee_id="S1")
    adm6, _ = svc6.auth.exchange_magic_link(svc6.auth.issue_magic_link("cfo6@co.com"))
    d6_tok, _ = svc6.auth.exchange_magic_link(svc6.auth.issue_magic_link("d6@co.com"))

    prog_sales = FavrProgramConfig(program_name="Sales SUV", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
    prog_tech = FavrProgramConfig(program_name="Tech Pickup", tax_year=2026, standard_vehicle_id="ford_f150_xl_2026")
    svc6.ledger.upsert_program("SALES_SUV", prog_sales)
    svc6.ledger.upsert_program("TECH_PICKUP", prog_tech)

    multi_emps: list[Employee] = []
    for idx in range(1, 6):
        multi_emps.append(
            Employee(
                employee_id=f"S{idx}",
                name=f"Sales {idx}",
                residence=Locality(city="San Francisco" if idx == 1 else "Dallas", state="CA" if idx == 1 else "TX", zip_code="94107" if idx == 1 else "75201"),
                driving_territory=Locality(city="San Francisco" if idx == 1 else "Dallas", state="CA" if idx == 1 else "TX", zip_code="94107" if idx == 1 else "75201"),
                hire_date=date(2026, 1, 1),
                department="Sales",
                cost_center="CC-100",
                program_id="SALES_SUV",
            )
        )
        multi_emps.append(
            Employee(
                employee_id=f"T{idx}",
                name=f"Tech {idx}",
                residence=Locality(city="Denver", state="CO", zip_code="80202"),
                driving_territory=Locality(city="Denver", state="CO", zip_code="80202"),
                hire_date=date(2026, 1, 1),
                department="FieldOps",
                cost_center="CC-200",
                program_id="TECH_PICKUP",
            )
        )
    for e in multi_emps:
        svc6.ledger.upsert_employee(e)
        vi = compute_vin_with_check_digit(f"1FA6P8CF0H53{e.employee_id:0>5}".replace("S", "1").replace("T", "2")[:17])
        dp = generate_sample_dec_page_pdf(None, "CSAA", f"P-{e.employee_id}", e.name, vi, date(2026, 1, 1), date(2026, 12, 31))
        prog_cost = Decimal("31500.00") if e.program_id == "SALES_SUV" else Decimal("39800.00")
        svc6.driver_onboard_section_606(
            adm6, e.program_id, e.employee_id, vi, "Ford" if e.program_id == "TECH_PICKUP" else "Toyota",
            "F-150" if e.program_id == "TECH_PICKUP" else "RAV4", 2026, prog_cost, 1500, dp,
            e.name, submitted_date=date(2026, 1, 8), coverage_start_date=date(2026, 1, 1),
        )

    c_jan = svc6.ledger.close_month_multi_profile(["SALES_SUV", "TECH_PICKUP"], "2026-01", store)
    seal_jan_before = c_jan["seal_sha256"]

    # Post retroactive adjustment into open 2026-02 referencing sealed 2026-01
    svc6.ledger.record_prior_period_adjustment(
        adj_id="ADJ-01",
        target_open_period_ym="2026-02",
        original_closed_period_ym="2026-01",
        employee_id="S1",
        adjustment_type="late_ca_2802_receipt",
        tax_free_delta=Decimal("0.00"),
        taxable_delta=Decimal("0.00"),
        true_up_delta=Decimal("185.50"),
        reason="Late Jan CA tire invoice",
    )
    c_feb = svc6.ledger.close_month_multi_profile(["SALES_SUV", "TECH_PICKUP"], "2026-02", store)
    seal_jan_after = svc6.ledger.list_period_closes()[0]["seal_sha256"]

    feb_items = svc6.ledger.get_period_line_items("2026-02")
    s1_feb = [r for r in feb_items if r["employee_id"] == "S1"][0]
    all_emps6 = svc6.ledger.list_employees()
    erp_dir = root / "erp_exports"
    gl_cc = export_gl_journal_by_cost_center_csv(feb_items, all_emps6, "2026-02", erp_dir / "gl_cc.csv")
    qbo_res = export_quickbooks_iif(feb_items, "2026-02", erp_dir / "qbo.iif")
    ns_res = export_netsuite_journal_csv(feb_items, all_emps6, "2026-02", erp_dir / "netsuite.csv")
    xero_res = export_xero_manual_journal_csv(feb_items, all_emps6, "2026-02", erp_dir / "xero.csv")

    # Verify Xero CSV signed sum == 0.00
    with (erp_dir / "xero.csv").open("r", encoding="utf-8") as fh:
        xero_sum = q_cent(sum((Decimal(r["*Amount"]) for r in csv.DictReader(fh)), Decimal("0.00")))

    roll_res = execute_year_end_rollover(svc6, "SALES_SUV", 2026, 2027, root / "rollover_out")
    d6_arts = svc6.list_downloadable_artifacts(d6_tok)
    dl_607 = svc6.download_artifact(d6_tok, "ART-2026-607-S1")

    j13_ok = (
        c_jan["total_employees"] == 10
        and c_jan["profile_verdicts"] == {"SALES_SUV": True, "TECH_PICKUP": True}
        and seal_jan_before == seal_jan_after
        and Decimal(s1_feb["ca_2802_true_up"]) == Decimal("185.50")
        and gl_cc["balanced"] is True
        and gl_cc["cost_center_count"] == 2
        and qbo_res["balanced"] is True
        and ns_res["balanced"] is True
        and xero_res["balanced"] is True
        and xero_sum == Decimal("0.00")
        and roll_res["section_607_pdf_count"] == 10
        and roll_res["renewal_links_issued"] == 10
        and len(d6_arts) == 1
        and dl_607["content_bytes"].startswith(b"%PDF-")
    )

    # ==================================================================
    # Judge 14: Phase 7 Encrypted Backups, 7-Yr IRS Guard, Data Expansion & CI
    # ==================================================================
    k_bkp = PiiVault.generate_key()
    v_bkp = PiiVault(k_bkp, key_id="bk1")
    bkp_src = root / "backup_src.sqlite"
    svc7 = FavrPortalService(bkp_src, pii_vault=v_bkp)
    svc7.auth.create_user("A7", "a7@co.com", "admin")
    svc7.ledger.upsert_program("MAIN", prog5)
    svc7.ledger.upsert_employee(
        Employee(
            employee_id="OLD_2017",
            name="Veteran Rep",
            residence=Locality(city="Austin", state="TX", zip_code="78701"),
            driving_territory=Locality(city="Austin", state="TX", zip_code="78701"),
            hire_date=date(2015, 1, 1),
            termination_date=date(2017, 6, 30),
        )
    )
    svc7.ledger.upsert_employee(
        Employee(
            employee_id="RECENT_2024",
            name="Recent Rep",
            residence=Locality(city="Dallas", state="TX", zip_code="75201"),
            driving_territory=Locality(city="Dallas", state="TX", zip_code="75201"),
            hire_date=date(2022, 1, 1),
            termination_date=date(2024, 5, 1),
        )
    )
    bkp_res = create_verified_backup(bkp_src, root / "bkp_dir", pii_vault=v_bkp)
    rest_db = root / "restored.sqlite"
    rest_res = restore_verified_backup(root / "bkp_dir", rest_db, pii_vault=v_bkp)
    rest_ledger = FavrPortalService(rest_db, pii_vault=v_bkp).ledger
    rest_emps = {e.employee_id: e for e in rest_ledger.list_employees()}

    wrong_bkp_rejected = False
    try:
        restore_verified_backup(root / "bkp_dir", root / "bad.sqlite", pii_vault=PiiVault(PiiVault.generate_key()))
    except Exception:
        wrong_bkp_rejected = True

    premature_purge_blocked = False
    try:
        purge_expired_pii(rest_ledger, svc7.auth, date(2026, 12, 1), min_retention_years=3)
    except ValueError:
        premature_purge_blocked = True

    purge_res = purge_expired_pii(rest_ledger, svc7.auth, date(2026, 12, 1), min_retention_years=7)
    after_purge_emps = {e.employee_id: e for e in rest_ledger.list_employees()}

    conn_test = open_sqlite_connection(root / "wal_check.sqlite", enable_wal=False)
    conn_test.close()
    pg_sql = adapt_sql_for_postgres("SELECT * FROM users WHERE email = '?' OR role = ?")

    ca_ev_rate, ca_ev_unit = store.get_fuel_price("CA", "electric")
    nat_ev_rate, _ = store.get_fuel_price("NATIONAL", "electric")
    ci_yaml = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    prod_compose = yaml.safe_load((REPO_ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8"))
    docs_ok = all(
        (REPO_ROOT / rel).exists()
        for rel in (
            "SECURITY.md",
            "CONTRIBUTING.md",
            "CHANGELOG.md",
            "deploy/Caddyfile",
            "docs/openratebook_data_guide.md",
        )
    )
    schema_paths = app.openapi()["paths"]
    p5_routes_ok = all(
        p in schema_paths
        for p in (
            "/api/portal/admin/roster-import",
            "/api/portal/admin/lifecycle-event",
            "/api/portal/admin/review-queue",
            "/api/portal/admin/review-declaration",
            "/api/portal/driver/trip",
            "/api/portal/exports",
            "/api/portal/exports/{artifact_id}",
        )
    )

    j14_ok = (
        bkp_res["encrypted"] is True
        and rest_res["audit_chain_intact"] is True
        and "OLD_2017" in rest_emps
        and wrong_bkp_rejected
        and premature_purge_blocked
        and purge_res["purged_employee_ids"] == ["OLD_2017"]
        and after_purge_emps["OLD_2017"].name.startswith("[PURGED_")
        and after_purge_emps["RECENT_2024"].name == "Recent Rep"
        and pg_sql == "SELECT * FROM users WHERE email = '?' OR role = %s"
        and len(store.vehicles) >= 24
        and ca_ev_unit == "USD_per_kWh"
        and ca_ev_rate == Decimal("0.325")
        and nat_ev_rate == Decimal("0.180")
        and "jobs" in ci_yaml
        and "caddy" in prod_compose.get("services", {})
        and docs_ok
        and p5_routes_ok
    )

    return {
        "judge_12_phase5_workflows_review_and_downloads": {
            "passed": j12_ok,
            "imported_employees": imp_res["employee_count"],
            "review_approved": rev1["status"] == "approved",
            "driver_403_company_export": driver_blocked_from_company_csv,
        },
        "judge_13_phase6_erp_adjustments_multiprofile_rollover": {
            "passed": j13_ok,
            "multi_profile_verdicts": c_jan["profile_verdicts"],
            "jan_seal_unchanged": seal_jan_before == seal_jan_after,
            "gl_cost_centers": gl_cc["cost_center_count"],
            "xero_net_sum": str(xero_sum),
            "rollover_607_pdfs": roll_res["section_607_pdf_count"],
        },
        "judge_14_phase7_backups_retention_and_oss_release": {
            "passed": j14_ok,
            "backup_encrypted": bkp_res["encrypted"],
            "wrong_backup_key_rejected": wrong_bkp_rejected,
            "irs_7yr_guard_enforced": premature_purge_blocked,
            "purged_ids": purge_res["purged_employee_ids"],
            "epa_vehicles_count": len(store.vehicles),
            "ca_ev_kwh_rate": str(ca_ev_rate),
        },
        "all_passed": j12_ok and j13_ok and j14_ok,
    }

"""Outside Judge 9: Portal E2E, RBAC Red-Team, Dec-Page PDF Parser, Clocks, and Audit Tamper Detection."""

from __future__ import annotations

import sqlite3
import tempfile
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from .auth import AuthError
from .dec_page_parser import (
    compute_vin_with_check_digit,
    generate_sample_dec_page_pdf,
    parse_insurance_dec_page_pdf,
    validate_vin_check_digit,
)
from .models import Employee, FavrProgramConfig, Locality
from .portal import FavrPortalService


def run_portal_e2e_judge(work_dir: Path | str | None = None) -> dict[str, Any]:
    """Run Outside Judge 9 verifying Rung 2 end-to-end."""
    if work_dir is None:
        with tempfile.TemporaryDirectory(prefix="openfavr_portal_judge_") as tmp:
            return _run_portal_judge_in_dir(Path(tmp))
    return _run_portal_judge_in_dir(Path(work_dir))


def _expect_auth_error(fn: Any, expected_status: int) -> bool:
    try:
        fn()
    except AuthError as exc:
        return exc.status_code == expected_status
    return False


def _run_portal_judge_in_dir(root: Path) -> dict[str, Any]:
    db_path = root / "portal.sqlite"
    svc = FavrPortalService(db_path)

    # 1. Create Admin, Payroll, Auditor, and 6 Drivers
    svc.auth.create_user("U-ADMIN", "cfo@company.com", "admin", password="StrongAdminPassword!2026")
    svc.auth.create_user("U-PAYROLL", "payroll@company.com", "payroll")
    svc.auth.create_user("U-AUDITOR", "cpa@auditfirm.com", "auditor")
    for i in range(1, 7):
        svc.auth.create_user(f"U-D{i}", f"d{i}@company.com", "driver", employee_id=f"P00{i}")

    # Magic-link auth + single-use replay check
    ml_admin = svc.auth.issue_magic_link("cfo@company.com")
    admin_token, _ = svc.auth.exchange_magic_link(ml_admin)
    replay_blocked_401 = _expect_auth_error(lambda: svc.auth.exchange_magic_link(ml_admin), 401)
    unauth_blocked_401 = _expect_auth_error(lambda: svc.auditor_get_bundle(None, "MAIN", 2026), 401)

    driver_tokens: dict[str, str] = {}
    for i in range(1, 7):
        ml = svc.auth.issue_magic_link(f"d{i}@company.com")
        tok, _ = svc.auth.exchange_magic_link(ml)
        driver_tokens[f"P00{i}"] = tok

    ml_aud = svc.auth.issue_magic_link("cpa@auditfirm.com")
    auditor_token, _ = svc.auth.exchange_magic_link(ml_aud)

    # 2. Admin sets up 6-driver multi-state program
    prog = FavrProgramConfig(
        program_name="Portal Live Program 2026",
        tax_year=2026,
        standard_vehicle_id="toyota_rav4_le_2026",
        retention_years=4,
    )
    locs = [
        ("San Francisco", "CA", "94107"),
        ("Los Angeles", "CA", "90012"),
        ("Dallas", "TX", "75201"),
        ("Miami", "FL", "33131"),
        ("Chicago", "IL", "60607"),
        ("Denver", "CO", "80202"),
    ]
    employees = [
        Employee(
            employee_id=f"P00{i}",
            name=f"Portal Driver {i}",
            residence=Locality(city=locs[i - 1][0], state=locs[i - 1][1], zip_code=locs[i - 1][2]),
            driving_territory=Locality(city=locs[i - 1][0], state=locs[i - 1][1], zip_code=locs[i - 1][2]),
            hire_date=date(2026, 1, 1),
            is_management=(i == 6),
        )
        for i in range(1, 7)
    ]
    svc.setup_program_and_roster(admin_token, "MAIN", prog, employees)

    # 3. Dec-page parser + VIN check-digit tests
    valid_vin = compute_vin_with_check_digit("1HGCV1F10LA000001")
    bad_vin = valid_vin[:8] + ("9" if valid_vin[8] != "9" else "8") + valid_vin[9:]
    vin_checks_ok = validate_vin_check_digit(valid_vin) and (not validate_vin_check_digit(bad_vin))

    compliant_pdf = generate_sample_dec_page_pdf(
        None,
        carrier="Pacific Mutual Auto",
        policy_number="PM-2026-9910",
        named_insured="Portal Driver 1",
        vin=valid_vin,
        effective_date=date(2026, 1, 1),
        expiration_date=date(2026, 6, 30),
        limits_str="100/300/50",
        comp_deductible=500,
        coll_deductible=500,
    )
    underinsured_pdf = generate_sample_dec_page_pdf(
        None,
        carrier="Budget Ins",
        policy_number="BI-2026-1002",
        named_insured="Bad Policy",
        vin=valid_vin,
        effective_date=date(2026, 1, 1),
        expiration_date=date(2026, 6, 30),
        limits_str="50/100/25",
        comp_deductible=None,
        coll_deductible=None,
    )
    ext_good = parse_insurance_dec_page_pdf(compliant_pdf, "100/300/50", as_of_date=date(2026, 1, 15))
    ext_bad = parse_insurance_dec_page_pdf(underinsured_pdf, "100/300/50", as_of_date=date(2026, 1, 15))
    dec_page_parser_passed = (
        vin_checks_ok
        and ext_good.meets_program_limits is True
        and ext_good.needs_human_review is False
        and ext_bad.meets_program_limits is False
        and ext_bad.needs_human_review is True
    )

    # 4. Drivers onboard via self-service (§6.06 e-sign + dec page PDF)
    for i in range(1, 7):
        eid = f"P00{i}"
        exp = date(2026, 6, 30) if i == 2 else date(2026, 12, 31)
        pdf_b = generate_sample_dec_page_pdf(
            None,
            carrier="Pacific Mutual Auto",
            policy_number=f"PM-2026-00{i}",
            named_insured=f"Portal Driver {i}",
            vin=valid_vin,
            effective_date=date(2026, 1, 1),
            expiration_date=exp,
            limits_str="100/300/50",
            comp_deductible=500,
            coll_deductible=500,
        )
        onb = svc.driver_onboard_section_606(
            token=driver_tokens[eid],
            program_id="MAIN",
            employee_id=eid,
            vin=valid_vin,
            make="Toyota",
            model="RAV4",
            model_year=2025,
            purchase_or_cap_cost=Decimal("31500.00"),
            odometer_reading=12000,
            dec_page_pdf_bytes=pdf_b,
            signer_name=f"Portal Driver {i}",
            submitted_date=date(2026, 1, 10),
            coverage_start_date=date(2026, 1, 1),
            declaration_type="initial",
        )
        assert onb["compliant_on_submission"] is True

    # 5. Drivers upload MileIQ-alias CSV (P001 includes 1 bad vague row -> rejected immediately)
    for i in range(1, 7):
        eid = f"P00{i}"
        extra = "2026-01-12,2026-01-13,SF,Oakland,business,30.0,business\n" if i == 1 else ""
        mileiq_csv = (
            "Date,Submitted Date,Start Location,End Location,Purpose,Distance (mi),Category\n"
            "2026-01-05,2026-01-06,Home Office,Client HQ,Enterprise account QBR,450.0,business\n"
            "2026-01-14,2026-01-15,Home Office,Regional Depot,Field inspection,420.0,business\n"
            "2026-01-22,2026-01-23,Home Office,Partner Site,Quarterly audit,400.0,business\n"
            + extra
        )
        up = svc.driver_upload_mileage_csv(
            driver_tokens[eid], "MAIN", eid, mileiq_csv, as_of_date=date(2026, 1, 31)
        )
        if i == 1:
            assert up["valid_trip_count"] == 3 and up["rejected_trip_count"] == 1

    # 6. CA Driver P001 submits §2802 claim; Admin approves; Month 1 closed + exported
    claim = svc.driver_submit_shortfall_claim(
        driver_tokens["P001"],
        employee_id="P001",
        period_ym="2026-01",
        state="CA",
        documented_actual_cost=Decimal("980.00"),
        claimed_true_up=Decimal("195.00"),
        receipt_ref="SF-INS-JAN-2026",
    )
    svc.admin_review_shortfall_claim(admin_token, claim["claim_id"], approve=True)
    close_out = svc.admin_close_month_and_export(admin_token, "MAIN", "2026-01", root / "exports")

    # 7. RBAC Red-Team checks
    cross_driver_blocked = _expect_auth_error(
        lambda: svc.driver_submit_shortfall_claim(
            driver_tokens["P001"], "P002", "2026-01", "CA", Decimal("100"), Decimal("50"), "X"
        ),
        403,
    )
    csv_spoof_blocked = _expect_auth_error(
        lambda: svc.driver_upload_mileage_csv(
            driver_tokens["P001"],
            "MAIN",
            "P001",
            "employee_id,trip_date,submitted_date,origin,destination,business_purpose,miles,classification\n"
            "P002,2026-01-10,2026-01-11,A,B,Client meeting,50,business\n",
        ),
        403,
    )
    driver_admin_blocked = _expect_auth_error(
        lambda: svc.admin_close_month_and_export(driver_tokens["P001"], "MAIN", "2026-02", root / "x"),
        403,
    )
    auditor_write_blocked = _expect_auth_error(
        lambda: svc.driver_submit_shortfall_claim(
            auditor_token, "P001", "2026-02", "CA", Decimal("100"), Decimal("50"), "X"
        ),
        403,
    )
    rbac_red_team_passed = all([
        replay_blocked_401,
        unauth_blocked_401,
        cross_driver_blocked,
        csv_spoof_blocked,
        driver_admin_blocked,
        auditor_write_blocked,
    ])

    # 8. Trigger & verify automated 30/60-day clocks (swap clock Day 26, 6-mo ins expiry, 45d missing trips, 6-driver floor)
    svc.ledger.record_event("EV-SWAP-P003", "P003", date(2026, 6, 20), "vehicle_swap", {"new_vehicle": "2026 Civic"})
    sweep = svc.run_clock_sweep(
        admin_token, "MAIN", as_of_date=date(2026, 7, 16), sink_path=root / "alerts.json"
    )
    categories = {a["category"] for a in sweep["report"]["alerts"]}
    clocks_passed = (
        "plan_min_employees" in categories
        and "section_606_clock" in categories
        and "insurance_expiration" in categories
        and "mileage_60_day_clock" in categories
        and (root / "alerts.json").exists()
        and len(sweep["dispatch"]["slack"]["blocks"]) >= 3
    )

    # 9. Auditor read-only verification + SQLite tamper detection
    bundle = svc.auditor_get_bundle(auditor_token, "MAIN", 2026, as_of_date=date(2026, 7, 16))
    chain_clean = bundle["audit_chain_intact"] is True and bundle["audit_event_count"] >= 20

    # Directly tamper one row in audit_events and assert verify_audit_chain catches it
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("UPDATE audit_events SET action = 'tampered_action' WHERE seq_id = 3")
        conn.commit()
    finally:
        conn.close()
    chain_after_tamper, failed_seq = svc.auth.verify_audit_chain()
    tamper_detected = (chain_after_tamper is False) and (failed_seq == 3)

    all_passed = all([
        rbac_red_team_passed,
        dec_page_parser_passed,
        clocks_passed,
        close_out["close"]["plan_compliant"] is True,
        close_out["exports"]["gl_journal"]["balanced"] is True,
        chain_clean,
        tamper_detected,
    ])

    return {
        "rbac_red_team_passed": rbac_red_team_passed,
        "dec_page_parser_passed": dec_page_parser_passed,
        "clocks_passed": clocks_passed,
        "clock_categories_triggered": sorted(categories),
        "month_1_tax_free": close_out["close"]["total_tax_free"],
        "gl_balanced": close_out["exports"]["gl_journal"]["balanced"],
        "audit_events_verified": bundle["audit_event_count"],
        "tamper_detected": tamper_detected,
        "all_passed": all_passed,
    }

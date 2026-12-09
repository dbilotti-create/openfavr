"""Move 37: Zero-InfoSec CFO Shadow X-Ray & Glass-Box Vendor/Allowance Auditor."""

from __future__ import annotations

import calendar
import csv
import io
import json
import re
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Literal

import yaml

from .calculator import calculate_fleet_rates
from .data_loader import SnapshotStore
from .excel_workbook import write_cfo_xray_workbook
from .mileage_validator import audit_mileage_logs, parse_mileage_csv
from .models import Employee, FavrProgramConfig, Locality, q_cent, q_four
from .pdf_renderer import render_board_switching_brief_pdf, render_employee_transition_letter_pdf
from .signoff_pack import build_prelaunch_signoff_pack
from .state_indemnification import simulate_state_indemnification


EMPLOYER_FICA_RATE = Decimal("0.0765")
EMPLOYEE_MARGINAL_TAX_RATE = Decimal("0.30")
XrayMode = Literal["flat_allowance", "commercial_vendor"]


def _norm_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.strip().lower())


def _first_val(row: dict[str, str], keys: tuple[str, ...], default: str = "") -> str:
    for k in keys:
        if k in row and row[k]:
            return row[k]
    return default


def _parse_money(raw: str, default: Decimal = Decimal("0.00")) -> Decimal:
    cleaned = raw.replace("$", "").replace(",", "").strip()
    return Decimal(cleaned) if cleaned else default


def _load_csv_text(csv_source: str | Path, allow_file_path: bool = True) -> str:
    if isinstance(csv_source, Path):
        if not allow_file_path:
            raise ValueError("File paths are disabled for untrusted X-Ray text inputs")
        return csv_source.read_text(encoding="utf-8-sig")
    txt = str(csv_source)
    if allow_file_path and "\n" not in txt and len(txt) < 260 and Path(txt).exists():
        return Path(txt).read_text(encoding="utf-8-sig")
    return txt


def parse_xray_fleet_csv(
    csv_source: str | Path,
    mode: XrayMode,
    default_flat_monthly: Decimal = Decimal("600.00"),
    default_saas_monthly: Decimal = Decimal("45.00"),
    allow_file_path: bool = True,
) -> tuple[list[Employee], dict[str, dict[str, Any]]]:
    """Parse an existing flat-allowance payroll CSV or commercial FAVR vendor rate sheet."""
    csv_text = _load_csv_text(csv_source, allow_file_path=allow_file_path)
    reader = csv.DictReader(io.StringIO(csv_text))
    employees: list[Employee] = []
    baseline_by_emp: dict[str, dict[str, Any]] = {}

    for idx, raw in enumerate(reader, start=1):
        n = {_norm_key(k): (v or "").strip() for k, v in raw.items() if k is not None}
        eid = _first_val(n, ("employeeid", "empid", "id", "filenumber"), f"XRAY{idx:03d}")
        name = _first_val(n, ("employeename", "name", "drivername", "driver"), f"Driver {idx}")
        city = _first_val(n, ("city", "residencecity"), "Unknown")
        state = _first_val(n, ("state", "residencestate"), "CA").upper()
        zip_code = re.sub(r"\D", "", _first_val(n, ("zipcode", "zip", "postalcode"), ""))[:5].zfill(5) if _first_val(n, ("zipcode", "zip", "postalcode")) else ""
        hire_raw = _first_val(n, ("hiredate", "startdate"), "2026-01-01")
        hire_dt = date.fromisoformat(hire_raw[:10])
        term_raw = _first_val(n, ("terminationdate", "termdate", "enddate"), "")
        term_dt = date.fromisoformat(term_raw[:10]) if term_raw else None
        miles_raw = _first_val(n, ("projectedannualbusinessmiles", "annualmiles", "businessmiles", "miles"), "15000")
        annual_miles = int(round(float(miles_raw.replace(",", ""))))

        is_mgmt = _first_val(n, ("ismanagement", "management", "manager"), "false").lower() in {"1", "true", "yes"}
        is_ctrl = _first_val(n, ("iscontrolemployee", "controlemployee", "officer"), "false").lower() in {"1", "true", "yes"}

        emp = Employee(
            employee_id=eid,
            name=name,
            residence=Locality(city=city, state=state, zip_code=zip_code),
            driving_territory=Locality(city=city, state=state, zip_code=zip_code),
            hire_date=hire_dt,
            termination_date=term_dt,
            projected_annual_business_miles=annual_miles,
            is_management=is_mgmt,
            is_control_employee=is_ctrl,
        )
        employees.append(emp)

        if mode == "flat_allowance":
            monthly_all = _parse_money(
                _first_val(n, ("currentmonthlyallowance", "monthlyallowance", "flatallowance", "carallowance")),
                default_flat_monthly,
            )
            ann_explicit_raw = _first_val(n, ("currentannualallowance", "annualallowance"))
            ann_paid = _parse_money(ann_explicit_raw, q_cent(monthly_all * Decimal("12")))
            baseline_by_emp[eid] = {
                "vendor_monthly_fixed": q_cent(monthly_all),
                "vendor_variable_rate": Decimal("0.0000"),
                "vendor_saas_monthly": Decimal("0.00"),
                "current_annual_explicit": bool(ann_explicit_raw),
                "current_annual_reimbursement": q_cent(ann_paid),
                "vendor_saas_annual": Decimal("0.00"),
                "current_employer_fica": q_cent(ann_paid * EMPLOYER_FICA_RATE),
            }
        else:
            v_fixed = _parse_money(
                _first_val(n, ("vendormonthlyfixed", "monthlyfixed", "fixedrate", "vendorfixed")),
                Decimal("0.00"),
            )
            v_var = _parse_money(
                _first_val(n, ("vendorvariablerate", "variablerate", "cpm", "permilerate")),
                Decimal("0.0000"),
            )
            v_paid_explicit = _first_val(n, ("vendorannualpaid", "annualreimbursement", "currentannualreimbursement"))
            if v_paid_explicit:
                ann_paid = _parse_money(v_paid_explicit)
            else:
                ann_paid = q_cent((v_fixed * Decimal("12")) + (Decimal(annual_miles) * v_var))
            v_saas_mo = _parse_money(
                _first_val(n, ("vendorsaasmonthly", "saasmonthly", "monthlyfee", "adminfee")),
                default_saas_monthly,
            )
            baseline_by_emp[eid] = {
                "vendor_monthly_fixed": q_cent(v_fixed),
                "vendor_variable_rate": q_four(v_var),
                "vendor_saas_monthly": q_cent(v_saas_mo),
                "current_annual_explicit": bool(v_paid_explicit),
                "current_annual_reimbursement": q_cent(ann_paid),
                "vendor_saas_annual": q_cent(v_saas_mo * Decimal("12")),
                "current_employer_fica": Decimal("0.00"),
            }

    return employees, baseline_by_emp


def _schedule_proration_factor(emp: Employee, tax_year: int) -> tuple[Decimal, Decimal]:
    """Return (active_month_equivalents, 6dp_annual_proration_factor) aligned to monthly payroll schedules."""
    yr_start = date(tax_year, 1, 1)
    yr_end = date(tax_year, 12, 31)
    act_start = max(yr_start, emp.hire_date)
    act_end = min(yr_end, emp.termination_date) if emp.termination_date else yr_end
    if act_end < act_start:
        return Decimal("0"), Decimal("0.000000")
    exact_months = Decimal("0")
    for m in range(1, 13):
        dim = calendar.monthrange(tax_year, m)[1]
        ms = date(tax_year, m, 1)
        me = date(tax_year, m, dim)
        os_d = max(act_start, ms)
        oe_d = min(act_end, me)
        if os_d <= oe_d:
            days_in = (oe_d - os_d).days + 1
            if days_in == dim:
                exact_months += Decimal("1")
            else:
                exact_months += Decimal(days_in) / Decimal(dim)
    proration_6dp = (exact_months / Decimal("12")).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    return exact_months, proration_6dp


def run_shadow_xray(
    fleet_csv: str | Path,
    mode: XrayMode,
    store: SnapshotStore,
    program: FavrProgramConfig | None = None,
    mileage_logs_csv: str | Path | None = None,
    vendor_name: str | None = None,
    default_flat_monthly: Decimal = Decimal("600.00"),
    default_saas_monthly: Decimal = Decimal("45.00"),
    allow_file_path: bool = True,
) -> dict[str, Any]:
    """Replay an existing allowance or vendor program side-by-side against Glass-Box OpenFAVR."""
    employees, baseline_by_emp = parse_xray_fleet_csv(
        fleet_csv,
        mode=mode,
        default_flat_monthly=default_flat_monthly,
        default_saas_monthly=default_saas_monthly,
        allow_file_path=allow_file_path,
    )
    if not employees:
        raise ValueError("X-Ray CSV produced zero employee rows")

    prog = program or FavrProgramConfig(
        program_name="OpenFAVR Transition Program 2026",
        tax_year=2026,
        standard_vehicle_id="toyota_rav4_le_2026",
        retention_years=4,
    )
    subject = vendor_name or ("Taxable Flat Car Allowance" if mode == "flat_allowance" else "Commercial FAVR SaaS Vendor")

    rates = calculate_fleet_rates(prog, employees, store)
    indemnification = simulate_state_indemnification(prog, employees, rates, store)
    indem_by_emp = {er.employee_id: er for er in indemnification.employees}

    irs_bombs: list[dict[str, str]] = []
    qualifying_roster = [e for e in employees if not e.is_control_employee]
    for e in employees:
        if e.is_control_employee:
            irs_bombs.append(
                {
                    "employee_id": e.employee_id,
                    "rule_id": "IRS-6.05-CONTROL-EMPLOYEE",
                    "severity": "ERROR",
                    "message": f"{e.name} flagged as control employee (ineligible for tax-free FAVR under Rev. Proc. 2019-46 §6.05).",
                }
            )
        if e.projected_annual_business_miles < 5000:
            irs_bombs.append(
                {
                    "employee_id": e.employee_id,
                    "rule_id": "IRS-6.05-MIN-MILEAGE",
                    "severity": "WARNING",
                    "message": f"{e.name} projected at {e.projected_annual_business_miles} mi/yr (< 5,000-mile annual safe harbor cliff).",
                }
            )

    if len(qualifying_roster) < 5:
        irs_bombs.append(
            {
                "employee_id": "PLAN",
                "rule_id": "IRS-6.01-MIN-EMPLOYEES",
                "severity": "ERROR",
                "message": f"Only {len(qualifying_roster)} eligible drivers (< 5 statutory minimum for FAVR plan).",
            }
        )
    mgmt_count = sum(1 for e in qualifying_roster if e.is_management)
    if qualifying_roster and mgmt_count * 2 > len(qualifying_roster):
        irs_bombs.append(
            {
                "employee_id": "PLAN",
                "rule_id": "IRS-6.01-NON-MANAGEMENT",
                "severity": "ERROR",
                "message": f"{mgmt_count}/{len(qualifying_roster)} eligible drivers are management (> 50% anti-discrimination ceiling).",
            }
        )

    actual_miles_by_emp: dict[str, Decimal] = {}
    actual_irs_cap_by_emp: dict[str, Decimal] = {}
    if mileage_logs_csv is not None:
        trips = parse_mileage_csv(
            _load_csv_text(mileage_logs_csv, allow_file_path=allow_file_path),
            allow_file_path=False,
        )
        m_audit = audit_mileage_logs(trips, employees, [], prog)
        for tr in m_audit.valid_trips:
            actual_miles_by_emp[tr.employee_id] = actual_miles_by_emp.get(tr.employee_id, Decimal("0.00")) + tr.miles
            trip_cap = tr.miles * store.get_irs_standard_mileage_rate(prog.tax_year, tr.trip_date)
            actual_irs_cap_by_emp[tr.employee_id] = (
                actual_irs_cap_by_emp.get(tr.employee_id, Decimal("0.00")) + trip_cap
            )
        for iss in m_audit.issues:
            irs_bombs.append(
                {
                    "employee_id": iss.employee_id,
                    "rule_id": iss.rule_id,
                    "severity": iss.severity,
                    "message": iss.message,
                }
            )

    driver_rows: list[dict[str, Any]] = []
    paga_red_flags: list[dict[str, Any]] = []

    tot_curr_reimb = Decimal("0.00")
    tot_curr_fica = Decimal("0.00")
    tot_curr_saas = Decimal("0.00")
    tot_openfavr_payout = Decimal("0.00")
    tot_openfavr_fica = Decimal("0.00")
    tot_openfavr_total_cost = Decimal("0.00")
    tot_emp_take_home_gain = Decimal("0.00")
    tot_paga_exposure = Decimal("0.00")
    tot_miles = 0

    plan_disqualified = any(
        b.get("employee_id") == "PLAN" and b.get("severity") == "ERROR"
        for b in irs_bombs
    )
    any_emp_disqualified = False
    rules = store.irs_params["statutory_rules"]
    min_yr_floor = Decimal(str(rules["min_annual_business_miles"]))
    min_prog_pct = Decimal(str(rules["min_program_mileage_pct"]))
    blended_irs_rate = (
        store.get_irs_standard_mileage_rate(prog.tax_year, date(prog.tax_year, 1, 15))
        + store.get_irs_standard_mileage_rate(prog.tax_year, date(prog.tax_year, 12, 15))
    ) / Decimal("2")

    for emp in employees:
        eid = emp.employee_id
        rate = rates[eid]
        br = rate.breakdown
        base = baseline_by_emp[eid]
        exact_months, proration = _schedule_proration_factor(emp, prog.tax_year)
        prorated_miles = Decimal(emp.projected_annual_business_miles) * (exact_months / Decimal("12"))
        annual_miles_int = int(round(float(prorated_miles)))
        tot_miles += annual_miles_int

        openfavr_annual = q_cent(
            (br.monthly_fixed_payment * Decimal("12") * proration)
            + (Decimal(annual_miles_int) * br.variable_rate_per_mile)
        )

        if base["current_annual_explicit"]:
            curr_reimb = base["current_annual_reimbursement"]
        elif mode == "flat_allowance":
            curr_reimb = q_cent(base["vendor_monthly_fixed"] * exact_months)
        else:
            curr_reimb = q_cent(
                (base["vendor_monthly_fixed"] * exact_months)
                + (Decimal(annual_miles_int) * base["vendor_variable_rate"])
            )

        if mode == "flat_allowance":
            curr_fica = q_cent(curr_reimb * EMPLOYER_FICA_RATE)
            curr_saas = Decimal("0.00")
        else:
            curr_fica = base["current_employer_fica"]
            curr_saas = q_cent(base["vendor_saas_monthly"] * exact_months)
        curr_emp_total = q_cent(curr_reimb + curr_fica + curr_saas)

        req_prorated_miles = q_cent(
            max(min_yr_floor, min_prog_pct * Decimal(prog.projected_annual_business_miles))
            * (exact_months / Decimal("12"))
        )
        emp_disqualified = plan_disqualified or emp.is_control_employee or (prorated_miles < req_prorated_miles)
        if emp_disqualified:
            any_emp_disqualified = True
            if mileage_logs_csv is None:
                proposed_tax_free = Decimal("0.00")
                proposed_taxable = openfavr_annual
            else:
                irs_cap = q_cent(actual_irs_cap_by_emp.get(eid, Decimal("0.00")))
                proposed_tax_free = min(openfavr_annual, irs_cap)
                proposed_taxable = q_cent(max(Decimal("0.00"), openfavr_annual - proposed_tax_free))
        else:
            proposed_tax_free = openfavr_annual
            proposed_taxable = Decimal("0.00")

        proposed_employer_fica = q_cent(proposed_taxable * EMPLOYER_FICA_RATE)
        openfavr_emp_total = q_cent(openfavr_annual + proposed_employer_fica)
        emp_cost_delta = q_cent(curr_emp_total - openfavr_emp_total)

        if mode == "flat_allowance":
            curr_emp_net = q_cent(curr_reimb * (Decimal("1.00") - EMPLOYEE_MARGINAL_TAX_RATE))
        else:
            curr_emp_net = curr_reimb
        proposed_emp_net = q_cent(
            proposed_tax_free + (proposed_taxable * (Decimal("1.00") - EMPLOYEE_MARGINAL_TAX_RATE))
        )
        take_home_delta = q_cent(proposed_emp_net - curr_emp_net)

        tot_curr_reimb = q_cent(tot_curr_reimb + curr_reimb)
        tot_curr_fica = q_cent(tot_curr_fica + curr_fica)
        tot_curr_saas = q_cent(tot_curr_saas + curr_saas)
        tot_openfavr_payout = q_cent(tot_openfavr_payout + openfavr_annual)
        tot_openfavr_fica = q_cent(tot_openfavr_fica + proposed_employer_fica)
        tot_openfavr_total_cost = q_cent(tot_openfavr_total_cost + openfavr_emp_total)
        tot_emp_take_home_gain = q_cent(tot_emp_take_home_gain + take_home_delta)

        er = indem_by_emp.get(eid)
        if er is not None and curr_reimb < openfavr_annual:
            shortfall = q_cent(openfavr_annual - curr_reimb)
            paga_pen = Decimal("2300.00") if er.state == "CA" else Decimal("0.00")
            est_exp = q_cent(shortfall * Decimal("1.10") + paga_pen)
            tot_paga_exposure = q_cent(tot_paga_exposure + est_exp)
            paga_red_flags.append(
                {
                    "employee_id": eid,
                    "name": emp.name,
                    "state": er.state,
                    "zip_code": emp.residence.zip_code,
                    "statute": er.statute,
                    "current_annual_reimbursement": str(curr_reimb),
                    "openfavr_annual_payout": str(openfavr_annual),
                    "annual_shortfall": str(shortfall),
                    "estimated_legal_exposure": str(est_exp),
                    "insurance_granularity": br.insurance_granularity,
                    "citations": ", ".join(br.insurance_serff_citations) if br.insurance_serff_citations else br.dmv_citation,
                }
            )

        driver_rows.append(
            {
                "employee_id": eid,
                "name": emp.name,
                "city": emp.residence.city,
                "state": emp.residence.state,
                "zip_code": emp.residence.zip_code,
                "annual_miles": int(round(float(prorated_miles))),
                "unprorated_annual_miles": emp.projected_annual_business_miles,
                "proration_factor": f"{proration:.6f}",
                "proposed_disqualified": emp_disqualified,
                "proposed_tax_free": str(proposed_tax_free),
                "proposed_taxable": str(proposed_taxable),
                "proposed_employer_fica": str(proposed_employer_fica),
                "proposed_employee_net": str(proposed_emp_net),
                "current_annual_reimbursement": str(curr_reimb),
                "current_employer_total_cost": str(curr_emp_total),
                "openfavr_monthly_fixed": str(br.monthly_fixed_payment),
                "openfavr_variable_rate": str(br.variable_rate_per_mile),
                "openfavr_annual_payout": str(openfavr_annual),
                "employer_cost_delta": str(emp_cost_delta),
                "employee_take_home_delta": str(take_home_delta),
                "insurance_granularity": br.insurance_granularity,
                "insurance_uncertainty_pct": str(br.insurance_uncertainty_pct * Decimal("100")),
                "serff_citations": br.insurance_serff_citations,
                "dmv_citation": br.dmv_citation,
            }
        )

    curr_total_cost = q_cent(tot_curr_reimb + tot_curr_fica + tot_curr_saas)
    cash_savings = q_cent(curr_total_cost - tot_openfavr_total_cost)
    savings_pct = (
        q_cent((cash_savings / curr_total_cost) * Decimal("100"))
        if curr_total_cost > Decimal("0.00")
        else Decimal("0.00")
    )
    compliance_tax_status = (
        "plan_disqualified_taxable_reclass"
        if plan_disqualified
        else ("employee_tax_reclassifications" if any_emp_disqualified else "projected_tax_free_subject_to_substantiation")
    )

    return {
        "mode": mode,
        "subject_name": subject,
        "program_name": prog.program_name,
        "tax_year": prog.tax_year,
        "snapshot": {
            "snapshot_id": store.snapshot_id,
            "manifest_sha256": store.manifest_sha256,
            "fuel_week_ending": str(store.eia_fuel["week_ending"]),
            "ratebook_db_loaded": store.ratebook_store is not None,
            "bls_cpi_applied": store.apply_bls_insurance_cpi,
        },
        "summary": {
            "driver_count": len(employees),
            "total_annual_miles": tot_miles,
            "current_reimbursement_paid": str(tot_curr_reimb),
            "current_employer_fica": str(tot_curr_fica),
            "current_saas_fees": str(tot_curr_saas),
            "current_total_employer_cost": str(curr_total_cost),
            "openfavr_annual_payout": str(tot_openfavr_payout),
            "openfavr_employer_fica": str(tot_openfavr_fica),
            "openfavr_total_employer_cost": str(tot_openfavr_total_cost),
            "annual_employer_cash_savings": str(cash_savings),
            "savings_pct": str(savings_pct),
            "annual_employee_take_home_gain": str(tot_emp_take_home_gain),
            "strict_state_p95_reserve": str(indemnification.total_recommended_true_up_reserve),
            "paga_red_flag_count": len(paga_red_flags),
            "estimated_paga_exposure": str(tot_paga_exposure),
            "irs_bomb_count": len(irs_bombs),
            "compliance_tax_status": compliance_tax_status,
            "insurance_bls_cpi_applied": store.apply_bls_insurance_cpi,
        },
        "paga_red_flags": paga_red_flags,
        "irs_bombs": irs_bombs,
        "driver_rows": driver_rows,
        "_employees": employees,
        "_program": prog,
    }


def export_xray_cutover_pack(
    xray_report: dict[str, Any],
    store: SnapshotStore,
    output_dir: Path | str,
    pii_encryption_enabled: bool = False,
) -> dict[str, Any]:
    """Write Board Switching Brief PDF, ready-to-launch configs, CPA Binder, and Transition Letters."""
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    employees: list[Employee] = xray_report["_employees"]
    program: FavrProgramConfig = xray_report["_program"]

    serializable = {k: v for k, v in xray_report.items() if not k.startswith("_")}
    json_path = out / "xray_report.json"
    json_path.write_text(json.dumps(serializable, indent=2) + "\n", encoding="utf-8")

    # Driver variance CSV
    var_path = out / "driver_variance.csv"
    with var_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(
            [
                "employee_id",
                "name",
                "city",
                "state",
                "zip_code",
                "annual_miles",
                "current_annual_reimbursement",
                "current_employer_total_cost",
                "openfavr_monthly_fixed",
                "openfavr_variable_rate",
                "openfavr_annual_payout",
                "employer_cost_delta",
                "employee_take_home_delta",
                "insurance_granularity",
                "serff_citations",
            ]
        )
        for r in xray_report["driver_rows"]:
            w.writerow(
                [
                    r["employee_id"],
                    r["name"],
                    r["city"],
                    r["state"],
                    r["zip_code"],
                    r["annual_miles"],
                    r["current_annual_reimbursement"],
                    r["current_employer_total_cost"],
                    r["openfavr_monthly_fixed"],
                    r["openfavr_variable_rate"],
                    r["openfavr_annual_payout"],
                    r["employer_cost_delta"],
                    r["employee_take_home_delta"],
                    r["insurance_granularity"],
                    "|".join(r["serff_citations"]),
                ]
            )

    brief_pdf = render_board_switching_brief_pdf(serializable, out / "board_switching_brief.pdf")
    xlsx_path = write_cfo_xray_workbook(serializable, out / "cfo_financial_model.xlsx")

    # Ready-to-run program.yaml + roster.csv for immediate OpenFAVR cutover
    prog_path = out / "program.yaml"
    prog_path.write_text(yaml.safe_dump(program.model_dump(mode="json"), sort_keys=False), encoding="utf-8")

    roster_path = out / "roster.csv"
    with roster_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(
            [
                "employee_id",
                "name",
                "residence_city",
                "residence_state",
                "residence_zip",
                "territory_city",
                "territory_state",
                "territory_zip",
                "hire_date",
                "projected_annual_business_miles",
                "is_management",
                "is_control_employee",
            ]
        )
        for e in employees:
            w.writerow(
                [
                    e.employee_id,
                    e.name,
                    e.residence.city,
                    e.residence.state,
                    e.residence.zip_code,
                    e.driving_territory.city,
                    e.driving_territory.state,
                    e.driving_territory.zip_code,
                    e.hire_date.isoformat(),
                    e.projected_annual_business_miles,
                    str(e.is_management).lower(),
                    str(e.is_control_employee).lower(),
                ]
            )

    signoff_res = build_prelaunch_signoff_pack(
        program=program,
        employees=employees,
        store=store,
        output_dir=out,
        pii_encryption_enabled=pii_encryption_enabled,
    )

    letters_dir = out / "employee_transition_letters"
    letters_dir.mkdir(parents=True, exist_ok=True)
    letter_paths: list[str] = []
    for r in xray_report["driver_rows"]:
        lp = render_employee_transition_letter_pdf(
            program.program_name,
            r,
            letters_dir / f"transition_{r['employee_id']}.pdf",
        )
        letter_paths.append(str(lp.resolve()))

    return {
        "output_dir": str(out.resolve()),
        "xray_report_json": str(json_path.resolve()),
        "driver_variance_csv": str(var_path.resolve()),
        "board_switching_brief_pdf": str(brief_pdf.resolve()),
        "cfo_financial_model_xlsx": str(xlsx_path.resolve()),
        "cpa_prelaunch_signoff_binder_pdf": signoff_res["binder_pdf"],
        "program_yaml": str(prog_path.resolve()),
        "roster_csv": str(roster_path.resolve()),
        "transition_letter_count": len(letter_paths),
        "summary": serializable["summary"],
    }

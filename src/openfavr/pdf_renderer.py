"""PyMuPDF PDF renderer for Plan Documents, §6.07 Depreciation Statements, and CPA Sign-Off Binders."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pymupdf

from .models import FavrProgramConfig, q_cent


def _wrap_text_to_width(text: str, fontsize: float, max_width: float = 524.0) -> list[str]:
    """Word-wrap text using measured PyMuPDF glyph widths, splitting long tokens if needed."""
    cleaned = text.strip()
    if not cleaned:
        return [""]
    words = cleaned.split()
    wrapped: list[str] = []
    current = ""
    for word in words:
        cand = f"{current} {word}".strip() if current else word
        if pymupdf.get_text_length(cand, fontname="helv", fontsize=fontsize) <= max_width:
            current = cand
            continue
        if current:
            wrapped.append(current)
            current = ""
        if pymupdf.get_text_length(word, fontname="helv", fontsize=fontsize) <= max_width:
            current = word
        else:
            chunk = ""
            for ch in word:
                if pymupdf.get_text_length(chunk + ch, fontname="helv", fontsize=fontsize) <= max_width:
                    chunk += ch
                else:
                    if chunk:
                        wrapped.append(chunk)
                    chunk = ch
            current = chunk
    if current:
        wrapped.append(current)
    return wrapped or [""]


def _render_lines_to_pdf(
    title: str,
    subtitle: str,
    lines: list[str],
    output_pdf: Path | str,
) -> Path:
    out = Path(output_pdf)
    out.parent.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open()
    lines_per_page = 46

    wrapped_entries: list[tuple[str, float]] = []
    for raw in lines:
        is_heading = raw.startswith("#")
        fontsize = 10.5 if is_heading else 9.0
        plain = raw.replace("**", "").replace("`", "").lstrip("# ")
        for seg in _wrap_text_to_width(plain, fontsize=fontsize):
            wrapped_entries.append((seg, fontsize))

    chunks = [wrapped_entries[i : i + lines_per_page] for i in range(0, max(1, len(wrapped_entries)), lines_per_page)]
    for page_num, chunk in enumerate(chunks, start=1):
        page = doc.new_page(width=612, height=792)
        page.insert_text((44, 42), title, fontsize=13)
        page.insert_text((44, 58), f"{subtitle}  |  Page {page_num} of {len(chunks)}", fontsize=8.5)
        y = 82
        for seg, fontsize in chunk:
            page.insert_text((44, y), seg, fontsize=fontsize)
            y += 14.5
    doc.set_metadata(
        {
            "title": title,
            "author": "OpenFAVR",
            "subject": subtitle,
            "creator": "OpenFAVR",
            "producer": "OpenFAVR",
            "creationDate": "D:20260101000000Z",
            "modDate": "D:20260101000000Z",
        }
    )
    pdf_bytes = doc.tobytes(garbage=3, deflate=True, clean=True, no_new_id=True)
    # Normalize PDF trailer /ID array to fixed bytes so identical logical inputs yield identical SHA-256
    import re as _re

    pdf_bytes = _re.sub(
        rb"/ID\s*\[\s*<[0-9A-Fa-f]+>\s*<[0-9A-Fa-f]+>\s*\]",
        b"/ID [<00000000000000000000000000000000> <00000000000000000000000000000000>]",
        pdf_bytes,
    )
    out.write_bytes(pdf_bytes)
    doc.close()
    return out


def render_plan_document_pdf(
    program: FavrProgramConfig,
    plan_markdown: str,
    output_pdf: Path | str,
) -> Path:
    """Render an Accountable Plan Document into a printable multi-page PDF."""
    lines = [ln.rstrip() for ln in plan_markdown.splitlines()]
    return _render_lines_to_pdf(
        title=f"FAVR Accountable Plan Document - {program.program_name}",
        subtitle=f"IRS Rev. Proc. 2019-46 Section 6 | Tax Year {program.tax_year}",
        lines=lines,
        output_pdf=output_pdf,
    )


def render_section_607_pdf(
    program: FavrProgramConfig,
    w2_row: dict[str, Any],
    output_pdf: Path | str,
) -> Path:
    """Render an employee's IRS Rev. Proc. 2019-46 §6.07 Annual Depreciation Statement PDF."""
    nontaxable_total = w2_row.get(
        "annual_nontaxable_reimbursement", w2_row["w2_box_12_code_l_nontaxable"]
    )
    lines = [
        f"Employer Program: {program.program_name} (Tax Year {program.tax_year})",
        f"Employee: {w2_row['employee_name']} ({w2_row['employee_id']}) | State: {w2_row['state']}",
        f"Statutory Deadline: Within 30 days after December 31, {program.tax_year}",
        "",
        "=== Annual Reimbursement & Depreciation Summary ===",
        f"Months Covered: {w2_row['months_active']}",
        f"Substantiated Business Miles (IRC 274(d)): {w2_row['total_substantiated_miles']} mi",
        f"Annual Fixed Payments: ${w2_row['annual_fixed_paid']}",
        f"Annual Variable Payments: ${w2_row['annual_variable_paid']}",
        f"Annual High-Mileage Payments (Taxable): ${w2_row['annual_high_mileage_paid']}",
        f"Strict-State True-Up Reimbursements: ${w2_row['annual_ca_2802_true_up']}",
        f"Total Paid: ${w2_row['annual_total_paid']}",
        f"Total Non-Taxable Accountable Plan Reimbursements: ${nontaxable_total}",
        f"W-2 Box 12 Code L (Reportable Only When Excess Paid): ${w2_row['w2_box_12_code_l_nontaxable']}",
        f"W-2 Box 1/3/5 Taxable Wages: ${w2_row['w2_box_1_3_5_taxable']}",
        f"Total Depreciation Included in Fixed Payments: ${w2_row['annual_depreciation_in_fixed']}",
    ]
    schedule = w2_row.get("period_depreciation_schedule") or []
    if schedule:
        lines.append("")
        lines.append("=== Periodic Fixed-Payment Depreciation Breakdown (§6.07(2)(b)) ===")
        for item in schedule:
            dt_tag = (
                f" | {item['cadence']} paid {item['payment_date']}"
                if item.get("payment_date") and item.get("cadence")
                else (f" | paid {item['payment_date']}" if item.get("payment_date") else "")
            )
            lines.append(
                f"  {item['period_ym']}: active_days={item['active_days']}/{item['days_in_month']} | "
                f"fixed_paid=${item['fixed_paid']} | depreciation_in_fixed=${item['depreciation_in_fixed']}{dt_tag}"
            )
    boundary = w2_row.get("next_year_pay_boundary_accrual")
    if boundary:
        lines.extend(
            [
                "",
                "=== Year-Boundary Accrual Reconciliation (§6.07(2)) ===",
                f"  Paid inside Tax Year {program.tax_year}: fixed_paid=${w2_row.get('tax_year_paid_fixed_total', w2_row['annual_fixed_paid'])} | "
                f"depreciation_in_fixed=${w2_row.get('tax_year_paid_depreciation_total', w2_row['annual_depreciation_in_fixed'])}",
                f"  Carryover Accrual ({boundary.get('period_start', '')}..{boundary.get('period_end', '')}, active_days={boundary['active_days']}, paid {boundary['payment_date']}): "
                f"fixed_paid=${boundary['fixed_paid']} | depreciation_in_fixed=${boundary['depreciation_in_fixed']}",
                f"  Reconciled Sealed {program.tax_year} Ledger Total: fixed_paid=${w2_row['annual_fixed_paid']} | depreciation_in_fixed=${w2_row['annual_depreciation_in_fixed']}",
            ]
        )
    lines.extend(
        [
            "",
            "=== Required Tax Notice & MACRS Election Explanation (Rev. Proc. 2019-46 §6.07(2)) ===",
            "You may not claim MACRS accelerated depreciation, Section 179 expensing,",
            "or actual-expense deductions on the business use of the covered automobile",
            "in any manner inconsistent with Rev. Proc. 2019-46 Sections 6.05 and 6.07.",
            "Using the standard mileage rate or FAVR allowance constitutes an election to",
            "exclude the automobile from MACRS under IRC §168(f)(1); if you switch to",
            "actual expenses in a later year, straight-line depreciation is required.",
        ]
    )
    return _render_lines_to_pdf(
        title=f"IRS Rev. Proc. 2019-46 Section 6.07 Annual Depreciation Statement ({program.tax_year})",
        subtitle=f"Employee {w2_row['employee_id']} - {w2_row['employee_name']}",
        lines=lines,
        output_pdf=output_pdf,
    )


def render_cpa_signoff_binder_pdf(
    program: FavrProgramConfig,
    w2_rows: list[dict[str, Any]],
    quarterly_941s: list[dict[str, Any]],
    snapshot_sha256: str,
    output_pdf: Path | str,
) -> Path:
    """Render an executive CPA & Counsel pre-close / year-end audit sign-off binder PDF."""
    tot_paid = q_cent(sum((Decimal(r["annual_total_paid"]) for r in w2_rows), Decimal("0.00")))
    tot_nontax = q_cent(
        sum(
            (Decimal(r.get("annual_nontaxable_reimbursement", r["w2_box_12_code_l_nontaxable"])) for r in w2_rows),
            Decimal("0.00"),
        )
    )
    tot_box12 = q_cent(sum((Decimal(r["w2_box_12_code_l_nontaxable"]) for r in w2_rows), Decimal("0.00")))
    tot_taxable = q_cent(sum((Decimal(r["w2_box_1_3_5_taxable"]) for r in w2_rows), Decimal("0.00")))
    tot_fica = q_cent(sum((Decimal(r["employer_fica_tax"]) for r in w2_rows), Decimal("0.00")))
    tot_tu = q_cent(sum((Decimal(r["annual_ca_2802_true_up"]) for r in w2_rows), Decimal("0.00")))

    lines = [
        f"Program: {program.program_name} | Tax Year: {program.tax_year}",
        f"Standard Vehicle: {program.standard_vehicle_id} | Retention: {program.retention_years} yrs",
        f"Data Snapshot SHA-256: {snapshot_sha256}",
        f"Covered Employees in Ledger: {len(w2_rows)}",
        "",
        "=== Annual Tie-Out Summary ===",
        f"Total Paid (Fixed + Variable + High-Mileage + True-Up): ${tot_paid:,.2f}",
        f"Total Non-Taxable Accountable Plan Reimbursements: ${tot_nontax:,.2f}",
        f"Total Form W-2 Box 12 Code L (Reportable Excess Cases): ${tot_box12:,.2f}",
        f"Total Form W-2 Box 1/3/5 (Taxable Wages): ${tot_taxable:,.2f}",
        f"Total Strict-State True-Up Reimbursements: ${tot_tu:,.2f}",
        f"Total Employer FICA on Taxable Wages: ${tot_fica:,.2f}",
        "",
        "=== Quarterly Form 941 Schedule ===",
    ]
    for q in quarterly_941s:
        lines.append(
            f"Q{q['quarter']} ({','.join(q['months_closed'])}): "
            f"Tax-Free=${q['total_tax_free_reimbursements']} | "
            f"941 Taxable=${q['total_taxable_wages_941']} | "
            f"True-Up=${q['total_ca_2802_true_up']} | FICA=${q['total_employer_fica']}"
        )

    lines.append("")
    lines.append("=== Per-Employee W-2 Box 12 Code L Ledger ===")
    for r in w2_rows:
        lines.append(
            f"{r['employee_id']} | {r['employee_name']} ({r['state']}) | "
            f"Miles={r['total_substantiated_miles']} | Paid=${r['annual_total_paid']} | "
            f"12L=${r['w2_box_12_code_l_nontaxable']} | Taxable=${r['w2_box_1_3_5_taxable']}"
        )

    return _render_lines_to_pdf(
        title=f"OpenFAVR CPA & Tax Counsel Audit Sign-Off Binder ({program.tax_year})",
        subtitle=f"{program.program_name} | Deterministic Snapshot {snapshot_sha256[:16]}",
        lines=lines,
        output_pdf=output_pdf,
    )


def render_prelaunch_signoff_binder_pdf(
    program: FavrProgramConfig,
    checklist_report: dict[str, Any],
    output_pdf: Path | str,
) -> Path:
    """Render an executive CPA & Employment Counsel Pre-Launch Review Binder PDF."""
    snap = checklist_report["snapshot"]
    indem = checklist_report["indemnification"]
    comp = checklist_report["comparison"]
    lines: list[str] = [
        f"Program: {program.program_name} | Tax Year: {program.tax_year}",
        f"Standard Auto: {checklist_report['standard_vehicle_summary']} | Retention: {program.retention_years} yrs",
        f"Covered Employees: {checklist_report['employee_count']} | Active Strict-State Drivers: {indem['strict_state_employee_count']}",
        "",
        "=== 1. Verified Public Data Snapshot & Freshness ===",
        f"Snapshot ID: {snap['snapshot_id']} | Manifest SHA-256: {snap['manifest_sha256']}",
        f"EIA Fuel Week Ending: {snap['fuel_week_ending']} (Age: {snap['fuel_age_days']} days as of {checklist_report['as_of_date']})",
        f"BLS Insurance CPI (CUUR0000SETE): {snap['bls_insurance_cpi_factor']}x (Applied: {snap['bls_cpi_applied']})",
        f"OpenRatebook ZIP Database Loaded: {snap['ratebook_db_loaded']}",
        "",
        "=== 2. Insurance Granularity & Uncertainty Disclosure ===",
    ]
    for g in checklist_report["insurance_granularity_breakdown"]:
        lines.append(
            f"  {g['state']} | Granularity={g['granularity']} | Drivers={g['driver_count']} | "
            f"Avg Annual=${g['avg_annual_insurance']} | Uncertainty=+/-{g['uncertainty_pct']}% | Sources={g['citations']}"
        )

    lines.extend(
        [
            "",
            "=== 3. Strict-State Indemnification & CA Labor Code 2802 Reserve Memo ===",
            f"Recommended True-Up Reserve (P95 / Combined Shock): ${indem['total_recommended_true_up_reserve']}",
            f"Worst-Case Statutory + PAGA Exposure Estimate: ${indem['total_worst_case_legal_exposure']}",
        ]
    )
    for row in indem["strict_state_drivers"][:15]:
        lines.append(
            f"  {row['employee_id']} ({row['state']} - {row['statute']}): "
            f"Payout=${row['baseline_favr_payout']} | P95 Shortfall=${row['mc_p95_shortfall']} | Reserve=${row['recommended_true_up_reserve']}"
        )

    lines.extend(
        [
            "",
            "=== 4. CFO 4-Way Annual Cost Comparison Summary ===",
            f"Savings vs Taxable Flat Allowance: ${comp['savings_vs_flat_allowance']}/yr",
            f"Savings vs Commercial SaaS ($40/driver/mo): ${comp['savings_vs_commercial_saas']}/yr",
        ]
    )
    for alt in comp["alternatives"]:
        lines.append(
            f"  {alt['name']}: Employer Total=${alt['total_employer_cost']} "
            f"(FICA=${alt['annual_employer_fica']}, SaaS=${alt['annual_saas_fee']}, Reserve=${alt['annual_true_up_reserve']})"
        )

    lines.extend(["", "=== 5. 12-Point Statutory & Operational Pre-Launch Checklist ==="])
    for gate in checklist_report["gates"]:
        lines.append(f"[{gate['status']}] {gate['gate_id']} - {gate['title']}: {gate['detail']}")

    lines.extend(
        [
            "",
            "=== 6. CPA & Employment Counsel Sign-Off Block (Non-Automated Attestation) ===",
            "Notice: OpenFAVR is calculation & compliance software; qualified CPA & employment counsel",
            "must review plan documents, §6.06 declarations, insurance limits, and §2802 escape-hatch",
            "policy language prior to production payroll rollout.",
            "",
            "Tax / CPA Reviewer Name: _______________________________   Date: ______________",
            "Employment Counsel Name: _______________________________   Date: ______________",
            "CFO / Plan Sponsor Sign-Off: ___________________________   Date: ______________",
        ]
    )

    return _render_lines_to_pdf(
        title=f"OpenFAVR CPA & Employment Counsel Pre-Launch Sign-Off Binder ({program.tax_year})",
        subtitle=f"{program.program_name} | Snapshot {snap['snapshot_id']} ({snap['manifest_sha256'][:16]})",
        lines=lines,
        output_pdf=output_pdf,
    )


def render_board_switching_brief_pdf(
    xray_report: dict[str, Any],
    output_pdf: Path | str,
) -> Path:
    """Render an executive Board & CFO Switching Brief PDF from a Move 37 X-Ray audit."""
    s = xray_report["summary"]
    snap = xray_report["snapshot"]
    lines: list[str] = [
        f"Audit Mode: {xray_report['mode']} | Benchmark Subject: {xray_report['subject_name']}",
        f"Program: {xray_report['program_name']} | Tax Year: {xray_report['tax_year']} | Drivers: {s['driver_count']}",
        f"Projected Business Miles: {s['total_annual_miles']:,} mi/yr",
        "",
        "=== 1. Headline CFO Financial Impact ===",
        f"Current Annual Employer Total Cost: ${s['current_total_employer_cost']}/yr",
        f"  (Current Reimbursements: ${s['current_reimbursement_paid']} | Employer FICA: ${s['current_employer_fica']} | Vendor SaaS: ${s['current_saas_fees']})",
        f"OpenFAVR Annual Employer Total Cost: ${s['openfavr_total_employer_cost']}/yr",
        f"  (OpenFAVR Tax-Free FAVR: ${s['openfavr_annual_payout']} | SaaS Fee: $0.00 | FICA: $0.00)",
        f"Net Annual Employer Cash Savings: ${s['annual_employer_cash_savings']}/yr ({s['savings_pct']}%)",
        f"Net Annual Employee Take-Home Pay Gain: +${s['annual_employee_take_home_gain']}/yr",
        f"Strict-State P95 True-Up Reserve Needed: ${s['strict_state_p95_reserve']}/yr",
        "",
        "=== 2. Vendor Under-Reimbursement & Strict-State PAGA Red Flags ===",
        f"Flagged Under-Paid Strict-State Drivers: {s['paga_red_flag_count']} | Est. Statutory/PAGA Exposure: ${s['estimated_paga_exposure']}",
    ]
    if xray_report["paga_red_flags"]:
        for flag in xray_report["paga_red_flags"][:15]:
            lines.append(
                f"  [RED FLAG] {flag['employee_id']} {flag['name']} ({flag['state']} {flag['zip_code']}): "
                f"Current=${flag['current_annual_reimbursement']} vs OpenFAVR=${flag['openfavr_annual_payout']} "
                f"(Shortfall=${flag['annual_shortfall']}, Granularity={flag['insurance_granularity']}, Sources={flag['citations']})"
            )
    else:
        lines.append("  No under-reimbursed strict-state drivers flagged relative to baseline rates.")

    lines.extend(
        [
            "",
            "=== 3. Latent IRS Rev. Proc. 2019-46 Disqualification Risks Detected ===",
            f"Total Latent IRS Risk Findings: {len(xray_report['irs_bombs'])}",
        ]
    )
    if xray_report["irs_bombs"]:
        for bomb in xray_report["irs_bombs"][:15]:
            lines.append(f"  [{bomb['severity']}] {bomb['rule_id']} ({bomb['employee_id']}): {bomb['message']}")
    else:
        lines.append("  Zero structural roster or mileage log disqualifiers detected.")

    lines.extend(
        [
            "",
            "=== 4. Glass-Box Actuarial Proof Chain ===",
            f"Data Snapshot: {snap['snapshot_id']} | SHA-256: {snap['manifest_sha256']}",
            f"EIA Fuel Week Ending: {snap['fuel_week_ending']} | OpenRatebook SERFF Loaded: {snap['ratebook_db_loaded']}",
            "Methodology: Every driver rate traces deterministically to EPA MSRP/MPG, EIA PADD fuel, and SERFF/DOI filings.",
            "",
            "=== 5. Driver-by-Driver Shadow Audit Schedule ===",
        ]
    )
    for row in xray_report["driver_rows"][:30]:
        lines.append(
            f"  {row['employee_id']} {row['name']} ({row['state']} {row['zip_code']}) | "
            f"Curr=${row['current_annual_reimbursement']} -> FAVR=${row['openfavr_annual_payout']} | "
            f"Emp Delta=${row['employer_cost_delta']} | TakeHome Delta=${row['employee_take_home_delta']} | "
            f"[{row['insurance_granularity']}]"
        )

    return _render_lines_to_pdf(
        title=f"OpenFAVR CFO X-Ray & Board Switching Brief ({xray_report['tax_year']})",
        subtitle=f"{xray_report['subject_name']} vs OpenFAVR | Snapshot {snap['snapshot_id']} ({snap['manifest_sha256'][:14]})",
        lines=lines,
        output_pdf=output_pdf,
    )


def render_employee_transition_letter_pdf(
    program_name: str,
    driver_row: dict[str, Any],
    output_pdf: Path | str,
) -> Path:
    """Render a clear 1-page Employee Vehicle Transition Letter PDF with zero-app assurance."""
    lines = [
        f"To: {driver_row['name']} ({driver_row['employee_id']})",
        f"Territory: {driver_row['city']}, {driver_row['state']} {driver_row['zip_code']}",
        f"Program: {program_name}",
        "",
        "=== Summary of Your New Localized FAVR Reimbursement ===",
        f"Projected Business Mileage Basis: {int(driver_row['annual_miles']):,} miles/year",
        f"Monthly Tax-Free Fixed Allowance: ${driver_row['openfavr_monthly_fixed']}/month",
        f"Variable Tax-Free Mileage Rate: ${driver_row['openfavr_variable_rate']}/mile",
        f"Projected Total Annual Tax-Free FAVR: ${driver_row['openfavr_annual_payout']}/year",
        f"Estimated Annual Take-Home Pay Improvement: +${driver_row['employee_take_home_delta']}/year",
        "",
        "=== Zero-Friction Driver Operations ===",
        "1. Keep your preferred mileage app (MileIQ, Stride, Everlance, or Driversnote).",
        "   No mandatory company GPS tracker or portal login is required.",
        "2. Insurance & vehicle declarations are submitted once via a 1-click secure upload link.",
        "3. In strict expense-indemnification states (e.g., CA Labor Code 2802 / IL / MA),",
        "   documented expenses exceeding FAVR are protected by automatic true-up floors.",
    ]
    return _render_lines_to_pdf(
        title=f"Vehicle Program Transition Summary - {driver_row['name']}",
        subtitle=f"{program_name} | Glass-Box OpenFAVR Schedule ({driver_row['insurance_granularity']})",
        lines=lines,
        output_pdf=output_pdf,
    )

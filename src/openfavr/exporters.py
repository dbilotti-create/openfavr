"""Payroll import CSVs (Gusto, ADP, Rippling, W-2 Box 12L) and balanced GL Journal exporter."""

from __future__ import annotations

import calendar
import csv
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from .models import Employee, q_cent


@dataclass(frozen=True)
class GlAccountMapping:
    """Configurable Chart of Accounts codes for GL & ERP journal exporters."""

    tax_free_expense_acct: str = "6120"
    taxable_wages_acct: str = "6125"
    employer_fica_acct: str = "6130"
    cash_clearing_acct: str = "1010"
    tax_free_name: str = "Vehicle Reimbursement Expense (Tax-Free FAVR)"
    taxable_wages_name: str = "Taxable Vehicle Allowance Wages"
    employer_fica_name: str = "Employer FICA Expense (FAVR Taxable Excess)"
    cash_clearing_name: str = "Cash / Payroll Clearing"


def _write_csv(path: Path | str, headers: list[str], rows: list[list[Any]]) -> Path:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(headers)
        w.writerows(rows)
    return out


def export_gusto_csv(line_items: list[dict[str, Any]], output_path: Path | str) -> Path:
    """Export Gusto off-cycle / recurring payroll CSV separating non-taxable reimbursements from taxable wages."""
    headers = [
        "employee_id",
        "employee_name",
        "reimbursement_nontaxable_usd",
        "bonus_taxable_car_allowance_usd",
        "memo",
    ]
    rows = []
    for item in line_items:
        tax_free = q_cent(Decimal(item["tax_free_reimbursement"]))
        taxable = q_cent(
            Decimal(item["taxable_high_mileage_wages"]) + Decimal(item["taxable_noncompliant_excess"])
        )
        if tax_free == Decimal("0.00") and taxable == Decimal("0.00"):
            continue
        rows.append(
            [
                item["employee_id"],
                item["employee_name"],
                f"{tax_free:.2f}",
                f"{taxable:.2f}",
                f"OpenFAVR {item['period_ym']} ({'compliant' if item['compliant'] else 'reclassified'})",
            ]
        )
    return _write_csv(output_path, headers, rows)


def export_adp_csv(
    line_items: list[dict[str, Any]],
    output_path: Path | str,
    company_code: str = "OFAVR",
    batch_id: str = "FAVR01",
) -> Path:
    """Export ADP Workforce Now batch earnings/reimbursement CSV."""
    headers = [
        "Co Code",
        "Batch ID",
        "File #",
        "Employee Name",
        "Adjust Ded Code NTFAVR",
        "Earnings 3 Code TXFAVR",
    ]
    rows = []
    for item in line_items:
        tax_free = q_cent(Decimal(item["tax_free_reimbursement"]))
        taxable = q_cent(
            Decimal(item["taxable_high_mileage_wages"]) + Decimal(item["taxable_noncompliant_excess"])
        )
        if tax_free == Decimal("0.00") and taxable == Decimal("0.00"):
            continue
        rows.append(
            [
                company_code,
                batch_id,
                item["employee_id"],
                item["employee_name"],
                f"{tax_free:.2f}",
                f"{taxable:.2f}",
            ]
        )
    return _write_csv(output_path, headers, rows)


def export_rippling_csv(line_items: list[dict[str, Any]], output_path: Path | str) -> Path:
    """Export Rippling payroll reimbursement + taxable earnings CSV."""
    headers = [
        "employee_id",
        "employee_name",
        "period",
        "favr_expense_reimbursement_nontaxable",
        "favr_taxable_vehicle_wages",
        "employer_fica_estimate",
    ]
    rows = []
    for item in line_items:
        tax_free = q_cent(Decimal(item["tax_free_reimbursement"]))
        taxable = q_cent(
            Decimal(item["taxable_high_mileage_wages"]) + Decimal(item["taxable_noncompliant_excess"])
        )
        fica = q_cent(Decimal(item["employer_fica_tax"]))
        if tax_free == Decimal("0.00") and taxable == Decimal("0.00"):
            continue
        rows.append(
            [
                item["employee_id"],
                item["employee_name"],
                item["period_ym"],
                f"{tax_free:.2f}",
                f"{taxable:.2f}",
                f"{fica:.2f}",
            ]
        )
    return _write_csv(output_path, headers, rows)


def export_gl_journal_csv(
    line_items: list[dict[str, Any]], period_ym: str, output_path: Path | str
) -> dict[str, Any]:
    """Export balanced double-entry accounting GL journal CSV (Debits == Credits)."""
    tot_tax_free = q_cent(sum((Decimal(i["tax_free_reimbursement"]) for i in line_items), Decimal("0.00")))
    tot_taxable = q_cent(
        sum(
            (
                Decimal(i["taxable_high_mileage_wages"]) + Decimal(i["taxable_noncompliant_excess"])
                for i in line_items
            ),
            Decimal("0.00"),
        )
    )
    tot_fica = q_cent(sum((Decimal(i["employer_fica_tax"]) for i in line_items), Decimal("0.00")))
    tot_cash = q_cent(tot_tax_free + tot_taxable + tot_fica)

    headers = ["period", "account_code", "account_name", "debit_usd", "credit_usd", "memo"]
    rows = [
        [period_ym, "6120", "Vehicle Reimbursement Expense (Tax-Free FAVR)", f"{tot_tax_free:.2f}", "0.00", f"OpenFAVR {period_ym}"],
        [period_ym, "6125", "Taxable Vehicle Allowance Wages", f"{tot_taxable:.2f}", "0.00", f"OpenFAVR {period_ym}"],
        [period_ym, "6130", "Employer FICA Expense (FAVR Taxable Excess)", f"{tot_fica:.2f}", "0.00", f"OpenFAVR {period_ym}"],
        [period_ym, "1010", "Cash / Payroll Clearing", "0.00", f"{tot_cash:.2f}", f"OpenFAVR {period_ym} settlement"],
    ]
    _write_csv(output_path, headers, rows)
    total_debits = q_cent(tot_tax_free + tot_taxable + tot_fica)
    total_credits = tot_cash
    return {
        "period_ym": period_ym,
        "output_path": str(output_path),
        "total_debits": str(total_debits),
        "total_credits": str(total_credits),
        "balanced": total_debits == total_credits,
    }


def export_w2_box12l_csv(
    w2_rows: list[dict[str, Any]], tax_year: int, output_path: Path | str
) -> Path:
    """Export year-end Form W-2 Box 12 Code L & Box 1/3/5 summary CSV."""
    headers = [
        "tax_year",
        "employee_id",
        "employee_name",
        "state",
        "substantiated_miles",
        "total_favr_and_true_up_paid",
        "annual_nontaxable_reimbursement",
        "w2_box_12_code_l_nontaxable",
        "w2_box_1_3_5_taxable",
        "employer_fica_tax",
        "annual_depreciation_in_fixed",
    ]
    rows = [
        [
            tax_year,
            r["employee_id"],
            r["employee_name"],
            r["state"],
            r["total_substantiated_miles"],
            r["annual_total_paid"],
            r.get("annual_nontaxable_reimbursement", r["w2_box_12_code_l_nontaxable"]),
            r["w2_box_12_code_l_nontaxable"],
            r["w2_box_1_3_5_taxable"],
            r["employer_fica_tax"],
            r["annual_depreciation_in_fixed"],
        ]
        for r in w2_rows
    ]
    return _write_csv(output_path, headers, rows)


def _period_end_iso(period_ym: str) -> str:
    yr_s, mo_s = period_ym.split("-")
    yr, mo = int(yr_s), int(mo_s)
    last_day = calendar.monthrange(yr, mo)[1]
    return f"{yr:04d}-{mo:02d}-{last_day:02d}"


def _group_totals_by_cost_center(
    line_items: list[dict[str, Any]],
    employees: list[Employee] | None = None,
) -> list[tuple[str, str, Decimal, Decimal, Decimal]]:
    emp_map = {e.employee_id: e for e in (employees or [])}
    buckets: dict[tuple[str, str], dict[str, Decimal]] = {}
    for item in line_items:
        emp = emp_map.get(item["employee_id"])
        dept = (emp.department if emp and emp.department else "General").strip() or "General"
        cc = (emp.cost_center if emp and emp.cost_center else "CORP-00").strip() or "CORP-00"
        b = buckets.setdefault(
            (dept, cc),
            {"tf": Decimal("0.00"), "tx": Decimal("0.00"), "fica": Decimal("0.00")},
        )
        b["tf"] = q_cent(b["tf"] + Decimal(item["tax_free_reimbursement"]))
        b["tx"] = q_cent(
            b["tx"] + Decimal(item["taxable_high_mileage_wages"]) + Decimal(item["taxable_noncompliant_excess"])
        )
        b["fica"] = q_cent(b["fica"] + Decimal(item["employer_fica_tax"]))

    out: list[tuple[str, str, Decimal, Decimal, Decimal]] = []
    for (dept, cc), sums in sorted(buckets.items()):
        out.append((dept, cc, sums["tf"], sums["tx"], sums["fica"]))
    return out


def export_gl_journal_by_cost_center_csv(
    line_items: list[dict[str, Any]],
    employees: list[Employee],
    period_ym: str,
    output_path: Path | str,
    mapping: GlAccountMapping | None = None,
) -> dict[str, Any]:
    """Export balanced GL journal CSV grouped by employee department & cost center."""
    m = mapping or GlAccountMapping()
    groups = _group_totals_by_cost_center(line_items, employees)
    headers = ["period", "department", "cost_center", "account_code", "account_name", "debit_usd", "credit_usd", "memo"]
    rows: list[list[Any]] = []
    tot_debits = Decimal("0.00")

    for dept, cc, tf, tx, fica in groups:
        if tf > Decimal("0.00"):
            rows.append([period_ym, dept, cc, m.tax_free_expense_acct, m.tax_free_name, f"{tf:.2f}", "0.00", f"OpenFAVR {period_ym}"])
            tot_debits = q_cent(tot_debits + tf)
        if tx > Decimal("0.00"):
            rows.append([period_ym, dept, cc, m.taxable_wages_acct, m.taxable_wages_name, f"{tx:.2f}", "0.00", f"OpenFAVR {period_ym}"])
            tot_debits = q_cent(tot_debits + tx)
        if fica > Decimal("0.00"):
            rows.append([period_ym, dept, cc, m.employer_fica_acct, m.employer_fica_name, f"{fica:.2f}", "0.00", f"OpenFAVR {period_ym}"])
            tot_debits = q_cent(tot_debits + fica)

    rows.append([period_ym, "ALL", "TREASURY", m.cash_clearing_acct, m.cash_clearing_name, "0.00", f"{tot_debits:.2f}", f"OpenFAVR {period_ym} settlement"])
    _write_csv(output_path, headers, rows)
    return {
        "period_ym": period_ym,
        "output_path": str(output_path),
        "cost_center_count": len(groups),
        "total_debits": str(tot_debits),
        "total_credits": str(tot_debits),
        "balanced": True,
    }


def export_quickbooks_iif(
    line_items: list[dict[str, Any]],
    period_ym: str,
    output_path: Path | str,
    mapping: GlAccountMapping | None = None,
) -> dict[str, Any]:
    """Export balanced QuickBooks Desktop/Online IIF General Journal file."""
    m = mapping or GlAccountMapping()
    dt = _period_end_iso(period_ym)
    tot_tf = q_cent(sum((Decimal(i["tax_free_reimbursement"]) for i in line_items), Decimal("0.00")))
    tot_tx = q_cent(
        sum(
            (Decimal(i["taxable_high_mileage_wages"]) + Decimal(i["taxable_noncompliant_excess"]) for i in line_items),
            Decimal("0.00"),
        )
    )
    tot_fica = q_cent(sum((Decimal(i["employer_fica_tax"]) for i in line_items), Decimal("0.00")))
    tot_cash = q_cent(tot_tf + tot_tx + tot_fica)

    lines = [
        "!TRNS\tTRNSTYPE\tDATE\tACCNT\tAMOUNT\tMEMO",
        "!SPL\tTRNSTYPE\tDATE\tACCNT\tAMOUNT\tMEMO",
        "!ENDTRNS",
        f"TRNS\tGENERAL JOURNAL\t{dt}\t{m.cash_clearing_acct}\t-{tot_cash:.2f}\tOpenFAVR {period_ym} settlement",
    ]
    if tot_tf > Decimal("0.00"):
        lines.append(f"SPL\tGENERAL JOURNAL\t{dt}\t{m.tax_free_expense_acct}\t{tot_tf:.2f}\t{m.tax_free_name}")
    if tot_tx > Decimal("0.00"):
        lines.append(f"SPL\tGENERAL JOURNAL\t{dt}\t{m.taxable_wages_acct}\t{tot_tx:.2f}\t{m.taxable_wages_name}")
    if tot_fica > Decimal("0.00"):
        lines.append(f"SPL\tGENERAL JOURNAL\t{dt}\t{m.employer_fica_acct}\t{tot_fica:.2f}\t{m.employer_fica_name}")
    lines.append("ENDTRNS")

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    net_sum = q_cent(-tot_cash + tot_tf + tot_tx + tot_fica)
    return {
        "format": "quickbooks_iif",
        "period_ym": period_ym,
        "output_path": str(out),
        "total_amount": str(tot_cash),
        "net_sum": str(net_sum),
        "balanced": net_sum == Decimal("0.00"),
    }


def export_netsuite_journal_csv(
    line_items: list[dict[str, Any]],
    employees: list[Employee],
    period_ym: str,
    output_path: Path | str,
    subsidiary: str = "Parent Company",
    mapping: GlAccountMapping | None = None,
) -> dict[str, Any]:
    """Export balanced NetSuite General Journal Import CSV with Department & Cost Center."""
    m = mapping or GlAccountMapping()
    dt = _period_end_iso(period_ym)
    ext_id = f"OPENFAVR-JE-{period_ym}"
    groups = _group_totals_by_cost_center(line_items, employees)
    headers = ["External ID", "Date", "Subsidiary", "Account", "Debit", "Credit", "Department", "Class", "Memo"]
    rows: list[list[Any]] = []
    tot_debits = Decimal("0.00")

    for dept, cc, tf, tx, fica in groups:
        for acct, amt, desc in (
            (m.tax_free_expense_acct, tf, m.tax_free_name),
            (m.taxable_wages_acct, tx, m.taxable_wages_name),
            (m.employer_fica_acct, fica, m.employer_fica_name),
        ):
            if amt > Decimal("0.00"):
                rows.append([ext_id, dt, subsidiary, acct, f"{amt:.2f}", "", dept, cc, desc])
                tot_debits = q_cent(tot_debits + amt)

    rows.append([ext_id, dt, subsidiary, m.cash_clearing_acct, "", f"{tot_debits:.2f}", "General", "TREASURY", m.cash_clearing_name])
    _write_csv(output_path, headers, rows)
    return {
        "format": "netsuite_csv",
        "period_ym": period_ym,
        "output_path": str(output_path),
        "total_debits": str(tot_debits),
        "total_credits": str(tot_debits),
        "balanced": True,
    }


def export_xero_manual_journal_csv(
    line_items: list[dict[str, Any]],
    employees: list[Employee],
    period_ym: str,
    output_path: Path | str,
    mapping: GlAccountMapping | None = None,
) -> dict[str, Any]:
    """Export balanced Xero Manual Journal CSV (*Amount signed: debits positive, credits negative)."""
    m = mapping or GlAccountMapping()
    dt = _period_end_iso(period_ym)
    narration = f"OpenFAVR Payroll Close {period_ym}"
    groups = _group_totals_by_cost_center(line_items, employees)
    headers = ["*Narration", "*Date", "Description", "*AccountCode", "*TaxType", "*Amount", "TrackingName1", "TrackingOption1"]
    rows: list[list[Any]] = []
    tot_debits = Decimal("0.00")

    for dept, cc, tf, tx, fica in groups:
        for acct, amt, desc in (
            (m.tax_free_expense_acct, tf, m.tax_free_name),
            (m.taxable_wages_acct, tx, m.taxable_wages_name),
            (m.employer_fica_acct, fica, m.employer_fica_name),
        ):
            if amt > Decimal("0.00"):
                rows.append([narration, dt, f"{desc} ({cc})", acct, "BAS Excluded", f"{amt:.2f}", "Department", dept])
                tot_debits = q_cent(tot_debits + amt)

    rows.append([narration, dt, m.cash_clearing_name, m.cash_clearing_acct, "BAS Excluded", f"-{tot_debits:.2f}", "Department", "General"])
    _write_csv(output_path, headers, rows)
    return {
        "format": "xero_csv",
        "period_ym": period_ym,
        "output_path": str(output_path),
        "total_debits": str(tot_debits),
        "net_sum": "0.00",
        "balanced": True,
    }

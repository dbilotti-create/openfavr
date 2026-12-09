"""Dependency-free OOXML (.xlsx) CFO Financial Model workbook generator."""

from __future__ import annotations

import io
import zipfile
from decimal import Decimal
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from .models import q_cent


CONTENT_TYPES_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/worksheets/sheet3.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/worksheets/sheet4.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/worksheets/sheet5.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>
"""

ROOT_RELS_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>
"""

STYLES_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <numFmts count="3">
    <numFmt numFmtId="164" formatCode="$#,##0.00;($#,##0.00);&quot;-&quot;"/>
    <numFmt numFmtId="165" formatCode="$0.0000"/>
    <numFmt numFmtId="166" formatCode="0.00%"/>
  </numFmts>
  <fonts count="4">
    <font><sz val="11"/><name val="Calibri"/><color rgb="FF0F172A"/></font>
    <font><b/><sz val="11"/><name val="Calibri"/><color rgb="FFFFFFFF"/></font>
    <font><b/><sz val="11"/><name val="Calibri"/><color rgb="FF0F172A"/></font>
    <font><b/><sz val="11"/><name val="Calibri"/><color rgb="FF1E3A8A"/></font>
  </fonts>
  <fills count="5">
    <fill><patternFill patternType="none"/></fill>
    <fill><patternFill patternType="gray125"/></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF0F172A"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFE2E8F0"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFFEF3C7"/></patternFill></fill>
  </fills>
  <borders count="3">
    <border><left/><right/><top/><bottom/><diagonal/></border>
    <border><left/><right/><top style="thin"><color rgb="FF64748B"/></top><bottom style="double"><color rgb="FF0F172A"/></bottom><diagonal/></border>
    <border><left style="thin"><color rgb="FFD97706"/></left><right style="thin"><color rgb="FFD97706"/></right><top style="thin"><color rgb="FFD97706"/></top><bottom style="thin"><color rgb="FFD97706"/></bottom><diagonal/></border>
  </borders>
  <cellStyleXfs count="1">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>
  </cellStyleXfs>
  <cellXfs count="10">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
    <xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1" applyAlignment="1"><alignment vertical="center" wrapText="1"/></xf>
    <xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>
    <xf numFmtId="165" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>
    <xf numFmtId="166" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>
    <xf numFmtId="3" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>
    <xf numFmtId="164" fontId="2" fillId="3" borderId="1" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1"/>
    <xf numFmtId="164" fontId="3" fillId="4" borderId="2" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1"/>
    <xf numFmtId="166" fontId="3" fillId="4" borderId="2" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1"/>
    <xf numFmtId="165" fontId="3" fillId="4" borderId="2" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1"/>
  </cellXfs>
  <cellStyles count="1">
    <cellStyle name="Normal" xfId="0" builtinId="0"/>
  </cellStyles>
</styleSheet>
"""


def _col_letter(col_idx: int) -> str:
    """Convert 1-based column index (1 -> A, 27 -> AA) to Excel column letters."""
    res: list[str] = []
    n = col_idx
    while n > 0:
        n, rem = divmod(n - 1, 26)
        res.append(chr(65 + rem))
    return "".join(reversed(res))


def _sanitize_xml_text(val: Any) -> str:
    text = str(val if val is not None else "")
    # Strip control characters forbidden in XML 1.0 except tab/newline/carriage-return
    cleaned = "".join(ch for ch in text if ch in ("\t", "\n", "\r") or ord(ch) >= 0x20)
    return escape(cleaned)


class _CellSpec:
    __slots__ = ("value", "style", "formula", "is_num")

    def __init__(
        self,
        value: Any,
        style: int = 0,
        formula: str | None = None,
        is_num: bool | None = None,
    ) -> None:
        self.value = value
        self.style = style
        self.formula = formula.lstrip("=") if formula else None
        if is_num is None:
            self.is_num = isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)
        else:
            self.is_num = is_num


def _render_worksheet_xml(rows: list[list[_CellSpec]], col_widths: list[float]) -> str:
    parts = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
    ]
    if col_widths:
        parts.append("  <cols>")
        for idx, width in enumerate(col_widths, start=1):
            parts.append(f'    <col min="{idx}" max="{idx}" width="{width:.1f}" customWidth="1"/>')
        parts.append("  </cols>")
    parts.append("  <sheetData>")
    for r_idx, row in enumerate(rows, start=1):
        parts.append(f'    <row r="{r_idx}">')
        for c_idx, cell in enumerate(row, start=1):
            ref = f"{_col_letter(c_idx)}{r_idx}"
            s_attr = f' s="{cell.style}"' if cell.style else ""
            if cell.formula is not None:
                f_xml = escape(cell.formula)
                v_num = str(cell.value) if cell.value is not None else "0"
                parts.append(f'      <c r="{ref}"{s_attr}><f>{f_xml}</f><v>{escape(v_num)}</v></c>')
            elif cell.is_num:
                parts.append(f'      <c r="{ref}"{s_attr}><v>{escape(str(cell.value))}</v></c>')
            else:
                txt = _sanitize_xml_text(cell.value)
                parts.append(f'      <c r="{ref}" t="inlineStr"{s_attr}><is><t xml:space="preserve">{txt}</t></is></c>')
        parts.append("    </row>")
    parts.append("  </sheetData>")
    parts.append("</worksheet>")
    return "\n".join(parts) + "\n"


def _d(val: Any, default: str = "0.00") -> Decimal:
    try:
        return Decimal(str(val))
    except Exception:
        return Decimal(default)


def build_cfo_xray_workbook_bytes(xray_report: dict[str, Any]) -> bytes:
    """Build a 5-sheet live-formula CFO X-Ray Excel workbook (.xlsx) using Python stdlib only."""
    summary = xray_report.get("summary", {})
    snapshot = xray_report.get("snapshot", {})
    driver_rows: list[dict[str, Any]] = list(xray_report.get("driver_rows", []))
    paga_flags: list[dict[str, Any]] = list(xray_report.get("paga_red_flags", []))
    mode = str(xray_report.get("mode", "flat_allowance"))

    driver_count = len(driver_rows)
    total_miles = int(summary.get("total_annual_miles", 0))
    curr_reimb = _d(summary.get("current_reimbursement_paid", "0.00"))
    curr_fica = _d(summary.get("current_employer_fica", "0.00"))
    curr_saas = _d(summary.get("current_saas_fees", "0.00"))
    curr_total = _d(summary.get("current_total_employer_cost", "0.00"))
    openfavr_payout = _d(summary.get("openfavr_annual_payout", "0.00"))
    openfavr_fica = _d(summary.get("openfavr_employer_fica", "0.00"))
    openfavr_total = _d(summary.get("openfavr_total_employer_cost", str(openfavr_payout + openfavr_fica)))
    compliance_tax_status = str(summary.get("compliance_tax_status", "projected_tax_free_subject_to_substantiation"))
    cash_savings = q_cent(curr_total - openfavr_total)
    savings_pct_ratio = (cash_savings / curr_total) if curr_total > Decimal("0.00") else Decimal("0.00")
    emp_take_home_gain = _d(summary.get("annual_employee_take_home_gain", "0.00"))
    p95_reserve = _d(summary.get("strict_state_p95_reserve", "0.00"))
    paga_exposure = _d(summary.get("estimated_paga_exposure", "0.00"))
    irs_bombs = int(summary.get("irs_bomb_count", 0))

    avg_flat_monthly = (
        q_cent(curr_reimb / Decimal(driver_count * 12))
        if mode == "flat_allowance" and driver_count > 0 and curr_reimb > Decimal("0.00")
        else Decimal("700.00")
    )
    avg_saas_monthly = (
        q_cent(curr_saas / Decimal(driver_count * 12))
        if mode == "commercial_vendor" and driver_count > 0 and curr_saas > Decimal("0.00")
        else Decimal("45.00")
    )
    fica_rate = Decimal("0.0765")
    emp_tax_rate = Decimal("0.30")
    irs_blended_rate = Decimal("0.7425")

    # Coordinate anchors used for cross-sheet formulas
    last_drv_row = max(2, 1 + driver_count)
    tot_drv_row = last_drv_row + 1
    paga_data_count = max(1, len(paga_flags))
    last_paga_row = 1 + paga_data_count
    tot_paga_row = last_paga_row + 1

    # --- Sheet 1: Executive Summary ---
    exec_rows: list[list[_CellSpec]] = [
        [
            _CellSpec("OpenFAVR CFO Shadow X-Ray — Executive Summary", 1),
            _CellSpec("Value", 1),
            _CellSpec("Audit Notes / Statutory Basis", 1),
        ],
        [_CellSpec("OpenFAVR Target Program"), _CellSpec(xray_report.get("program_name", "OpenFAVR Program")), _CellSpec("IRS Rev. Proc. 2019-46 Section 6")],
        [_CellSpec("Incumbent Program / Subject"), _CellSpec(xray_report.get("subject_name", "Current Program")), _CellSpec(f"Audit Mode: {mode}")],
        [_CellSpec("Tax Year"), _CellSpec(int(xray_report.get("tax_year", 2026)), 5), _CellSpec("IRS Notice 2026-10 / Announcement 2026-11")],
        [_CellSpec("Public Data Snapshot ID"), _CellSpec(snapshot.get("snapshot_id", "")), _CellSpec(f"Fuel Week Ending: {snapshot.get('fuel_week_ending', '')}")],
        [_CellSpec("Snapshot Manifest SHA-256"), _CellSpec(snapshot.get("manifest_sha256", "")), _CellSpec("Tamper-evident hash verified at load")],
        [_CellSpec("OpenRatebook SERFF DB"), _CellSpec("Loaded (ZIP/Territory Actuary)" if snapshot.get("ratebook_db_loaded") else "NAIC Fallback"), _CellSpec("Deterministic territory insurance rating")],
        [_CellSpec("KEY FINANCIAL METRICS", 1), _CellSpec("Live Formula", 1), _CellSpec("Cross-Sheet Link", 1)],
        [
            _CellSpec("Covered Driver Count"),
            _CellSpec(driver_count, 5, f"COUNTA('Driver Schedule'!A2:A{last_drv_row})"),
            _CellSpec("Count from Driver Schedule"),
        ],
        [
            _CellSpec("Projected Annual Business Miles"),
            _CellSpec(total_miles, 5, f"'Driver Schedule'!F{tot_drv_row}"),
            _CellSpec("Total miles across active territories"),
        ],
        [
            _CellSpec("Current Total Employer Annual Cost"),
            _CellSpec(curr_total, 2, f"'Driver Schedule'!H{tot_drv_row}"),
            _CellSpec("Reimbursement + Employer FICA + SaaS Fees"),
        ],
        [
            _CellSpec("OpenFAVR Total Employer Annual Cost"),
            _CellSpec(openfavr_total, 2, f"'Driver Schedule'!K{tot_drv_row}+'Driver Schedule'!S{tot_drv_row}"),
            _CellSpec(f"Status: {compliance_tax_status} | FICA=${openfavr_fica}"),
        ],
        [
            _CellSpec("Annual Employer Cash Savings"),
            _CellSpec(cash_savings, 6, "B11-B12"),
            _CellSpec("Current Employer Cost minus OpenFAVR"),
        ],
        [
            _CellSpec("Employer Savings Percentage"),
            _CellSpec(round(float(savings_pct_ratio), 4), 4, "IF(B11>0,B13/B11,0)"),
            _CellSpec("Net percentage cost reduction"),
        ],
        [
            _CellSpec("Annual Employee Net Take-Home Gain"),
            _CellSpec(emp_take_home_gain, 6, f"'Driver Schedule'!M{tot_drv_row}"),
            _CellSpec("Eliminates taxable allowance withholding drag"),
        ],
        [
            _CellSpec("Strict-State CA §2802 / PAGA Exposure"),
            _CellSpec(paga_exposure, 2, f"'CA 2802 Reserve'!I{tot_paga_row}"),
            _CellSpec("Statutory exposure where current pay < cost"),
        ],
        [
            _CellSpec("Strict-State P95 Recommended Reserve"),
            _CellSpec(p95_reserve, 2),
            _CellSpec("Employer escape-hatch true-up budget"),
        ],
        [
            _CellSpec("Latent IRS Rev. Proc. 2019-46 Disqualifiers"),
            _CellSpec(irs_bombs, 5),
            _CellSpec("5,000-mi floor, MSRP cap, §274(d) checks"),
        ],
    ]

    # --- Sheet 2: 4-Way Comparison ---
    saas_total = q_cent(Decimal(driver_count) * avg_saas_monthly * Decimal("12"))
    saas_all_in = q_cent(openfavr_total + saas_total)
    irs_reimb = q_cent(Decimal(total_miles) * irs_blended_rate)
    flat_reimb = q_cent(Decimal(driver_count) * avg_flat_monthly * Decimal("12"))
    flat_fica = q_cent(flat_reimb * fica_rate)
    flat_all_in = q_cent(flat_reimb + flat_fica)
    flat_take_home = q_cent(flat_reimb * (Decimal("1.00") - emp_tax_rate))

    openfavr_emp_net_total = sum(
        (_d(r.get("proposed_employee_net", r.get("openfavr_annual_payout", "0.00"))) for r in driver_rows),
        Decimal("0.00"),
    )

    comp_rows: list[list[_CellSpec]] = [
        [
            _CellSpec("Program Architecture", 1),
            _CellSpec("Annual Reimbursement", 1),
            _CellSpec("Employer FICA", 1),
            _CellSpec("Annual SaaS Fee", 1),
            _CellSpec("Total Employer Cost", 1),
            _CellSpec("Savings vs. Flat Allowance", 1),
            _CellSpec("Delta vs. OpenFAVR", 1),
            _CellSpec("Employee Net Take-Home", 1),
        ],
        [
            _CellSpec("OpenFAVR (Self-Hosted Glass-Box)"),
            _CellSpec(openfavr_payout, 2, f"'Driver Schedule'!K{tot_drv_row}"),
            _CellSpec(openfavr_fica, 2, f"'Driver Schedule'!S{tot_drv_row}"),
            _CellSpec(Decimal("0.00"), 2),
            _CellSpec(openfavr_total, 6, "SUM(B2:D2)"),
            _CellSpec(q_cent(flat_all_in - openfavr_total), 2, "$E$5-E2"),
            _CellSpec(Decimal("0.00"), 2, "E2-$E$2"),
            _CellSpec(q_cent(openfavr_emp_net_total), 2, f"'Driver Schedule'!T{tot_drv_row}"),
        ],
        [
            _CellSpec("Commercial FAVR SaaS (Motus / Cardata / mBurse)"),
            _CellSpec(openfavr_total, 2, f"'Driver Schedule'!K{tot_drv_row}"),
            _CellSpec(Decimal("0.00"), 2),
            _CellSpec(saas_total, 2, "'Executive Summary'!B9*Assumptions!B3*12"),
            _CellSpec(saas_all_in, 6, "SUM(B3:D3)"),
            _CellSpec(q_cent(flat_all_in - saas_all_in), 2, "$E$5-E3"),
            _CellSpec(q_cent(saas_all_in - openfavr_total), 2, "E3-$E$2"),
            _CellSpec(openfavr_total, 2, "B3"),
        ],
        [
            _CellSpec("IRS Standard Mileage (72.5¢ H1 / 76.0¢ H2 Blended)"),
            _CellSpec(irs_reimb, 2, f"'Driver Schedule'!F{tot_drv_row}*Assumptions!B6"),
            _CellSpec(Decimal("0.00"), 2),
            _CellSpec(Decimal("0.00"), 2),
            _CellSpec(irs_reimb, 6, "SUM(B4:D4)"),
            _CellSpec(q_cent(flat_all_in - irs_reimb), 2, "$E$5-E4"),
            _CellSpec(q_cent(irs_reimb - openfavr_total), 2, "E4-$E$2"),
            _CellSpec(irs_reimb, 2, "B4"),
        ],
        [
            _CellSpec("Taxable Flat Car Allowance (W-2 Wages)"),
            _CellSpec(flat_reimb, 2, "'Executive Summary'!B9*Assumptions!B2*12"),
            _CellSpec(flat_fica, 2, "B5*Assumptions!B4"),
            _CellSpec(Decimal("0.00"), 2),
            _CellSpec(flat_all_in, 6, "SUM(B5:D5)"),
            _CellSpec(Decimal("0.00"), 2, "$E$5-E5"),
            _CellSpec(q_cent(flat_all_in - openfavr_total), 2, "E5-$E$2"),
            _CellSpec(flat_take_home, 2, "B5*(1-Assumptions!B5)"),
        ],
    ]

    # --- Sheet 3: Driver Schedule ---
    drv_sheet_rows: list[list[_CellSpec]] = [
        [
            _CellSpec("Employee ID", 1),
            _CellSpec("Name", 1),
            _CellSpec("City", 1),
            _CellSpec("State", 1),
            _CellSpec("ZIP", 1),
            _CellSpec("Annual Miles", 1),
            _CellSpec("Current Annual Reimb.", 1),
            _CellSpec("Current Total Employer Cost", 1),
            _CellSpec("OpenFAVR Monthly Fixed", 1),
            _CellSpec("OpenFAVR Variable ($/mi)", 1),
            _CellSpec("OpenFAVR Annual Payout", 1),
            _CellSpec("Employer Cost Delta", 1),
            _CellSpec("Employee Take-Home Delta", 1),
            _CellSpec("Insurance Granularity", 1),
            _CellSpec("SERFF / DMV Citations", 1),
            _CellSpec("Coverage Proration", 1),
            _CellSpec("Proposed Taxable Flag", 1),
            _CellSpec("Current Taxable Flag", 1),
            _CellSpec("Proposed Employer FICA", 1),
            _CellSpec("Proposed Employee Net", 1),
            _CellSpec("Substantiated IRS Tax-Free Cap", 1),
            _CellSpec("Proposed Taxable Reimbursement", 1),
        ]
    ]
    curr_taxable_flag = 1 if mode == "flat_allowance" else 0
    if driver_rows:
        for idx, r in enumerate(driver_rows, start=2):
            c_reimb = _d(r.get("current_annual_reimbursement", "0.00"))
            c_total = _d(r.get("current_employer_total_cost", "0.00"))
            m_fixed = _d(r.get("openfavr_monthly_fixed", "0.00"))
            v_rate = _d(r.get("openfavr_variable_rate", "0.0000"), "0.0000")
            o_ann = _d(r.get("openfavr_annual_payout", "0.00"))
            prop_tax_free = _d(r.get("proposed_tax_free", "0.00"))
            prop_taxable = _d(r.get("proposed_taxable", "0.00"))
            prop_fica = _d(r.get("proposed_employer_fica", "0.00"))
            prop_net = _d(r.get("proposed_employee_net", str(o_ann)))
            emp_delta = q_cent(c_total - (o_ann + prop_fica))
            th_delta = _d(r.get("employee_take_home_delta", "0.00"))
            proration_val = _d(r.get("proration_factor", "1.000000"), "1.000000")
            prop_tax_flag = 1 if r.get("proposed_disqualified") else 0
            cits = list(r.get("serff_citations", []))
            cit_str = ", ".join(cits) if cits else str(r.get("dmv_citation", ""))
            drv_sheet_rows.append(
                [
                    _CellSpec(r.get("employee_id", "")),
                    _CellSpec(r.get("name", "")),
                    _CellSpec(r.get("city", "")),
                    _CellSpec(r.get("state", "")),
                    _CellSpec(r.get("zip_code", "")),
                    _CellSpec(int(r.get("annual_miles", 0)), 5),
                    _CellSpec(c_reimb, 2),
                    _CellSpec(c_total, 2),
                    _CellSpec(m_fixed, 2),
                    _CellSpec(v_rate, 3),
                    _CellSpec(o_ann, 2, f"ROUND(I{idx}*12*P{idx}+F{idx}*J{idx},2)"),
                    _CellSpec(emp_delta, 2, f"ROUND(H{idx}-(K{idx}+S{idx}),2)"),
                    _CellSpec(th_delta, 2, f"ROUND(T{idx}-(G{idx}*(1-R{idx}*Assumptions!$B$5)),2)"),
                    _CellSpec(r.get("insurance_granularity", "")),
                    _CellSpec(cit_str),
                    _CellSpec(proration_val, 0),
                    _CellSpec(prop_tax_flag, 5),
                    _CellSpec(curr_taxable_flag, 5),
                    _CellSpec(prop_fica, 2, f"ROUND(V{idx}*Assumptions!$B$4,2)"),
                    _CellSpec(prop_net, 2, f"ROUND(K{idx}-V{idx}*Assumptions!$B$5,2)"),
                    _CellSpec(prop_tax_free, 2),
                    _CellSpec(prop_taxable, 2, f"IF(Q{idx}=1,MAX(0,ROUND(K{idx}-U{idx},2)),0)"),
                ]
            )
    else:
        drv_sheet_rows.append(
            [_CellSpec("NONE"), _CellSpec("No drivers"), _CellSpec(""), _CellSpec(""), _CellSpec(""), _CellSpec(0, 5)]
            + [_CellSpec(Decimal("0.00"), 2) for _ in range(7)]
            + [_CellSpec("-"), _CellSpec("-"), _CellSpec(Decimal("1.000000"), 0), _CellSpec(0, 5), _CellSpec(0, 5), _CellSpec(Decimal("0.00"), 2), _CellSpec(Decimal("0.00"), 2), _CellSpec(Decimal("0.00"), 2), _CellSpec(Decimal("0.00"), 2)]
        )

    tot_tax_free_col = sum((_d(r.get("proposed_tax_free", "0.00")) for r in driver_rows), Decimal("0.00"))
    tot_taxable_col = sum((_d(r.get("proposed_taxable", "0.00")) for r in driver_rows), Decimal("0.00"))
    drv_sheet_rows.append(
        [
            _CellSpec("TOTAL", 6),
            _CellSpec(f"{driver_count} drivers", 6),
            _CellSpec("", 6),
            _CellSpec("", 6),
            _CellSpec("", 6),
            _CellSpec(total_miles, 5, f"SUM(F2:F{last_drv_row})"),
            _CellSpec(curr_reimb, 6, f"SUM(G2:G{last_drv_row})"),
            _CellSpec(curr_total, 6, f"SUM(H2:H{last_drv_row})"),
            _CellSpec("", 6),
            _CellSpec("", 6),
            _CellSpec(openfavr_payout, 6, f"SUM(K2:K{last_drv_row})"),
            _CellSpec(cash_savings, 6, f"SUM(L2:L{last_drv_row})"),
            _CellSpec(emp_take_home_gain, 6, f"SUM(M2:M{last_drv_row})"),
            _CellSpec("", 6),
            _CellSpec("", 6),
            _CellSpec("", 6),
            _CellSpec("", 6),
            _CellSpec("", 6),
            _CellSpec(openfavr_fica, 6, f"SUM(S2:S{last_drv_row})"),
            _CellSpec(q_cent(openfavr_emp_net_total), 6, f"SUM(T2:T{last_drv_row})"),
            _CellSpec(q_cent(tot_tax_free_col), 6, f"SUM(U2:U{last_drv_row})"),
            _CellSpec(q_cent(tot_taxable_col), 6, f"SUM(V2:V{last_drv_row})"),
        ]
    )

    # --- Sheet 4: CA 2802 Reserve ---
    paga_rows: list[list[_CellSpec]] = [
        [
            _CellSpec("Employee ID", 1),
            _CellSpec("Name", 1),
            _CellSpec("State", 1),
            _CellSpec("ZIP", 1),
            _CellSpec("Statute", 1),
            _CellSpec("Current Annual Reimb.", 1),
            _CellSpec("OpenFAVR Annual Payout", 1),
            _CellSpec("Annual Shortfall", 1),
            _CellSpec("Est. Legal / PAGA Exposure", 1),
            _CellSpec("Citations", 1),
        ]
    ]
    sum_curr_paga = Decimal("0.00")
    sum_open_paga = Decimal("0.00")
    sum_short_paga = Decimal("0.00")
    sum_exp_paga = Decimal("0.00")
    if paga_flags:
        for idx, p in enumerate(paga_flags, start=2):
            c_val = _d(p.get("current_annual_reimbursement", "0.00"))
            o_val = _d(p.get("openfavr_annual_payout", "0.00"))
            s_val = q_cent(max(Decimal("0.00"), o_val - c_val))
            e_val = _d(p.get("estimated_legal_exposure", "0.00"))
            sum_curr_paga = q_cent(sum_curr_paga + c_val)
            sum_open_paga = q_cent(sum_open_paga + o_val)
            sum_short_paga = q_cent(sum_short_paga + s_val)
            sum_exp_paga = q_cent(sum_exp_paga + e_val)
            paga_rows.append(
                [
                    _CellSpec(p.get("employee_id", "")),
                    _CellSpec(p.get("name", "")),
                    _CellSpec(p.get("state", "")),
                    _CellSpec(p.get("zip_code", "")),
                    _CellSpec(p.get("statute", "")),
                    _CellSpec(c_val, 2),
                    _CellSpec(o_val, 2),
                    _CellSpec(s_val, 2, f"MAX(0,G{idx}-F{idx})"),
                    _CellSpec(e_val, 2),
                    _CellSpec(p.get("citations", "")),
                ]
            )
    else:
        paga_rows.append(
            [
                _CellSpec("NONE"),
                _CellSpec("Zero strict-state under-reimbursements flagged"),
                _CellSpec("-"),
                _CellSpec("-"),
                _CellSpec("-"),
                _CellSpec(Decimal("0.00"), 2),
                _CellSpec(Decimal("0.00"), 2),
                _CellSpec(Decimal("0.00"), 2, "MAX(0,G2-F2)"),
                _CellSpec(Decimal("0.00"), 2),
                _CellSpec("-"),
            ]
        )

    paga_rows.append(
        [
            _CellSpec("TOTAL", 6),
            _CellSpec(f"{len(paga_flags)} flagged driver(s)", 6),
            _CellSpec("", 6),
            _CellSpec("", 6),
            _CellSpec("", 6),
            _CellSpec(sum_curr_paga, 6, f"SUM(F2:F{last_paga_row})"),
            _CellSpec(sum_open_paga, 6, f"SUM(G2:G{last_paga_row})"),
            _CellSpec(sum_short_paga, 6, f"SUM(H2:H{last_paga_row})"),
            _CellSpec(sum_exp_paga, 6, f"SUM(I2:I{last_paga_row})"),
            _CellSpec("", 6),
        ]
    )

    # --- Sheet 5: Assumptions ---
    assump_rows: list[list[_CellSpec]] = [
        [
            _CellSpec("CFO Sensitivity Input (Yellow Cells Editable)", 1),
            _CellSpec("Value", 1),
            _CellSpec("Statutory Basis / Formula Impact", 1),
        ],
        [
            _CellSpec("Flat Monthly Allowance Benchmark"),
            _CellSpec(avg_flat_monthly, 7),
            _CellSpec("Drives '4-Way Comparison'!B5 taxable allowance baseline"),
        ],
        [
            _CellSpec("Commercial FAVR SaaS Fee (per driver/month)"),
            _CellSpec(avg_saas_monthly, 7),
            _CellSpec("Drives '4-Way Comparison'!D3 vendor SaaS overhead"),
        ],
        [
            _CellSpec("Employer FICA Payroll Tax Rate"),
            _CellSpec(fica_rate, 8),
            _CellSpec("7.65% OASDI + Medicare on non-accountable flat allowances"),
        ],
        [
            _CellSpec("Employee Marginal Tax Rate"),
            _CellSpec(emp_tax_rate, 8),
            _CellSpec("Drives '4-Way Comparison'!H5 after-tax allowance take-home"),
        ],
        [
            _CellSpec("IRS 2026 Blended Standard Mileage Rate ($/mi)"),
            _CellSpec(irs_blended_rate, 9),
            _CellSpec("Average of 72.5¢ H1 (Notice 2026-10) & 76.0¢ H2 (Ann. 2026-11)"),
        ],
        [_CellSpec(""), _CellSpec(""), _CellSpec("")],
        [_CellSpec("PROVENANCE & GLASS-BOX METADATA", 1), _CellSpec("Value", 1), _CellSpec("Source", 1)],
        [_CellSpec("Snapshot ID"), _CellSpec(snapshot.get("snapshot_id", "")), _CellSpec("OpenFAVR immutable data snapshot")],
        [_CellSpec("Manifest SHA-256"), _CellSpec(snapshot.get("manifest_sha256", "")), _CellSpec("Verified at load time")],
        [_CellSpec("EIA Fuel Week Ending"), _CellSpec(snapshot.get("fuel_week_ending", "")), _CellSpec("U.S. EIA Weekly Retail Gasoline")],
        [_CellSpec("OpenRatebook SERFF Loaded"), _CellSpec(str(snapshot.get("ratebook_db_loaded", False))), _CellSpec("ZIP / Territory DOI rate filings")],
    ]

    sheets: list[tuple[str, list[list[_CellSpec]], list[float]]] = [
        ("Executive Summary", exec_rows, [38.0, 22.0, 46.0]),
        ("4-Way Comparison", comp_rows, [44.0, 20.0, 16.0, 18.0, 20.0, 22.0, 18.0, 22.0]),
        ("Driver Schedule", drv_sheet_rows, [14.0, 22.0, 18.0, 8.0, 10.0, 14.0, 20.0, 22.0, 20.0, 20.0, 20.0, 18.0, 22.0, 28.0, 44.0, 14.0, 14.0, 14.0, 18.0, 18.0, 20.0, 22.0]),
        ("CA 2802 Reserve", paga_rows, [14.0, 22.0, 8.0, 10.0, 30.0, 20.0, 20.0, 18.0, 22.0, 40.0]),
        ("Assumptions", assump_rows, [42.0, 18.0, 56.0]),
    ]

    wb_sheets_xml = "\n".join(
        f'    <sheet name="{escape(name)}" sheetId="{idx}" r:id="rId{idx}"/>'
        for idx, (name, _, _) in enumerate(sheets, start=1)
    )
    workbook_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
          xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets>
{wb_sheets_xml}
  </sheets>
</workbook>
"""

    wb_rels_items = "\n".join(
        f'  <Relationship Id="rId{idx}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{idx}.xml"/>'
        for idx in range(1, len(sheets) + 1)
    )
    styles_rel_id = len(sheets) + 1
    wb_rels_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
{wb_rels_items}
  <Relationship Id="rId{styles_rel_id}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>
"""

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", CONTENT_TYPES_XML.encode("utf-8"))
        zf.writestr("_rels/.rels", ROOT_RELS_XML.encode("utf-8"))
        zf.writestr("xl/workbook.xml", workbook_xml.encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels_xml.encode("utf-8"))
        zf.writestr("xl/styles.xml", STYLES_XML.encode("utf-8"))
        for idx, (_, rows, widths) in enumerate(sheets, start=1):
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", _render_worksheet_xml(rows, widths).encode("utf-8"))
    return buf.getvalue()


def write_cfo_xray_workbook(xray_report: dict[str, Any], output_path: Path | str) -> Path:
    """Write the CFO Shadow X-Ray live-formula .xlsx workbook to disk."""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(build_cfo_xray_workbook_bytes(xray_report))
    return out

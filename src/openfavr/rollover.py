"""Year-end IRS Form W-2 Box 12L, §6.07 Depreciation Statement & New Tax-Year Rollover."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from .exporters import export_w2_box12l_csv
from .pdf_renderer import render_cpa_signoff_binder_pdf, render_section_607_pdf
from .portal import FavrPortalService


def execute_year_end_rollover(
    portal: FavrPortalService,
    program_id: str,
    from_year: int,
    to_year: int,
    output_dir: Path | str,
    email_sender: Any | None = None,
    base_url: str = "http://localhost:8000",
) -> dict[str, Any]:
    """Generate year-end tax/§6.07 artifacts and roll active drivers into the next tax year."""
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    store = portal._store()
    prog = portal.ledger.get_program(program_id)

    w2_rows = portal.ledger.annual_w2_summary(from_year)
    q941s = [portal.ledger.quarterly_941_summary(from_year, q) for q in range(1, 5)]

    w2_csv = export_w2_box12l_csv(w2_rows, from_year, out / f"w2_box12l_{from_year}.csv")
    cpa_pdf = render_cpa_signoff_binder_pdf(
        prog,
        w2_rows,
        q941s,
        store.manifest_sha256,
        out / f"cpa_yearend_binder_{from_year}.pdf",
    )

    portal.ledger.register_export_artifact(
        artifact_id=f"ART-{from_year}-W2-CSV",
        period_ym=f"{from_year}-12",
        artifact_type="w2_box12l_csv",
        filename=w2_csv.name,
        file_path=w2_csv,
        media_type="text/csv",
        employee_id=None,
    )
    portal.ledger.register_export_artifact(
        artifact_id=f"ART-{from_year}-CPA-BINDER",
        period_ym=f"{from_year}-12",
        artifact_type="cpa_yearend_binder_pdf",
        filename=cpa_pdf.name,
        file_path=cpa_pdf,
        media_type="application/pdf",
        employee_id=None,
    )

    sec607_paths: list[str] = []
    for row in w2_rows:
        eid = row["employee_id"]
        pdf_p = render_section_607_pdf(prog, row, out / "section_607" / f"section_607_{eid}_{from_year}.pdf")
        sec607_paths.append(str(pdf_p.resolve()))
        portal.ledger.register_export_artifact(
            artifact_id=f"ART-{from_year}-607-{eid}",
            period_ym=f"{from_year}-12",
            artifact_type="section_607_pdf",
            filename=pdf_p.name,
            file_path=pdf_p,
            media_type="application/pdf",
            employee_id=eid,
        )

    next_program_id = f"{program_id}_{to_year}"
    next_prog = prog.model_copy(
        update={
            "tax_year": to_year,
            "program_name": f"{prog.program_name} ({to_year})",
        }
    )
    portal.ledger.upsert_program(next_program_id, next_prog)

    jan1_next = date(to_year, 1, 1)
    active_emps = [
        e for e in portal.ledger.list_employees()
        if e.termination_date is None or e.termination_date >= jan1_next
    ]
    renewal_links: list[dict[str, str]] = []
    for emp in active_emps:
        tok = portal.auth.issue_action_token(
            employee_id=emp.employee_id,
            action_type="section_606_upload",
            program_id=next_program_id,
            ttl_hours=24 * 30,
            single_use=True,
        )
        url = f"{base_url.rstrip('/')}/action/{tok}"
        renewal_links.append({"employee_id": emp.employee_id, "action_token": tok, "action_url": url})
        if email_sender is not None:
            email_sender.send_email(
                f"{emp.employee_id.lower()}@openfavr.local",
                f"Action Required by Jan 30: {to_year} Annual §6.06 Vehicle Renewal & {from_year} §6.07 Tax Statement",
                f"Your {from_year} IRS §6.07 depreciation statement is ready.\nSubmit your {to_year} annual declaration by Jan 30:\n{url}\n",
            )

    return {
        "from_year": from_year,
        "to_year": to_year,
        "next_program_id": next_program_id,
        "w2_csv": str(w2_csv.resolve()),
        "cpa_yearend_binder_pdf": str(cpa_pdf.resolve()),
        "section_607_pdf_count": len(sec607_paths),
        "renewal_links_issued": len(renewal_links),
        "renewal_links": renewal_links,
    }

"""Generator for auditor-ready Release Acceptance #2 payroll reconciliation sign-off packs."""

from __future__ import annotations

import json
import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from .crypto import PiiVault
from .dec_page_parser import compute_vin_with_check_digit
from .exporters import export_w2_box12l_csv
from .models import Employee, FavrProgramConfig, Locality, MileageTrip, VehicleDeclaration
from .portal import FavrPortalService


def _loc(city: str, state: str, zip_code: str) -> Locality:
    return Locality(city=city, state=state, zip_code=zip_code)


def generate_ra2_signoff_report(output_dir: Path | str) -> dict[str, Any]:
    """Run the complete multi-profile RA-2 annual payroll fixture and emit Markdown + JSON sign-off pack."""
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="openfavr_ra2_") as tmp_dir:
        tmp = Path(tmp_dir)
        db_path = tmp / "ra2_signoff.sqlite"
        exp_dir = tmp / "exports"
        vault = PiiVault(PiiVault.generate_key())
        svc = FavrPortalService(db_path, pii_vault=vault)

        svc.auth.create_user("U-RA2-ADM", "payroll-review@openfavr.local", "admin", password="StrongPassword2026!")
        tok, _ = svc.auth.authenticate_password("payroll-review@openfavr.local", "StrongPassword2026!")

        p_west = FavrProgramConfig(program_name="West SUV", tax_year=2026, standard_vehicle_id="toyota_rav4_le_2026")
        p_east = FavrProgramConfig(program_name="East Sedan", tax_year=2026, standard_vehicle_id="honda_accord_lx_2026")

        emps_west = [
            Employee(
                employee_id="W1",
                name="Alice West",
                residence=_loc("San Francisco", "CA", "94107"),
                driving_territory=_loc("San Francisco", "CA", "94107"),
                hire_date=date(2025, 1, 1),
                projected_annual_business_miles=15000,
                program_id="WEST",
            ),
            Employee(
                employee_id="W2",
                name="Bob MidyearHire",
                residence=_loc("Dallas", "TX", "75201"),
                driving_territory=_loc("Dallas", "TX", "75201"),
                hire_date=date(2026, 4, 1),
                projected_annual_business_miles=12000,
                program_id="WEST",
            ),
            Employee(
                employee_id="W3",
                name="Carol TermUnder5k",
                residence=_loc("Austin", "TX", "78701"),
                driving_territory=_loc("Austin", "TX", "78701"),
                hire_date=date(2025, 1, 1),
                termination_date=date(2026, 6, 30),
                projected_annual_business_miles=15000,
                program_id="WEST",
            ),
            Employee(
                employee_id="W4",
                name="Dave ControlIneligible",
                residence=_loc("Miami", "FL", "33131"),
                driving_territory=_loc("Miami", "FL", "33131"),
                hire_date=date(2025, 1, 1),
                is_control_employee=True,
                projected_annual_business_miles=15000,
                program_id="WEST",
            ),
            Employee(
                employee_id="W5",
                name="Elena WestCont",
                residence=_loc("Phoenix", "AZ", "85004"),
                driving_territory=_loc("Phoenix", "AZ", "85004"),
                hire_date=date(2025, 1, 1),
                projected_annual_business_miles=15000,
                program_id="WEST",
            ),
        ]
        emps_east = [
            Employee(
                employee_id="E1",
                name="Frank EastCont",
                residence=_loc("Chicago", "IL", "60607"),
                driving_territory=_loc("Chicago", "IL", "60607"),
                hire_date=date(2025, 1, 1),
                projected_annual_business_miles=15000,
                program_id="EAST",
            ),
            Employee(
                employee_id="E2",
                name="Grace Replacement",
                residence=_loc("Denver", "CO", "80202"),
                driving_territory=_loc("Denver", "CO", "80202"),
                hire_date=date(2026, 7, 1),
                projected_annual_business_miles=15000,
                program_id="EAST",
            ),
            Employee(
                employee_id="E3",
                name="Henry EastCont",
                residence=_loc("Columbus", "OH", "43215"),
                driving_territory=_loc("Columbus", "OH", "43215"),
                hire_date=date(2025, 1, 1),
                projected_annual_business_miles=15000,
                program_id="EAST",
            ),
        ]
        svc.setup_program_and_roster(tok, "WEST", p_west, emps_west)
        svc.setup_program_and_roster(tok, "EAST", p_east, emps_east)

        all_emps = emps_west + emps_east
        for idx, emp in enumerate(all_emps):
            vin = compute_vin_with_check_digit(f"1HGBH41J0MN1092{idx:02d}")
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
        # Rejected >60-day late trip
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

        # CA strict-state documented shortfall claim for Jan 2026 on W1
        svc.ledger.record_shortfall_claim(
            "CLM-W1-JAN",
            "W1",
            "2026-01",
            "CA",
            Decimal("1500.00"),
            Decimal("0.00"),
            receipt_ref="REC-W1-JAN",
            status="pending",
        )
        svc.admin_review_shortfall_claim(tok, "CLM-W1-JAN", approve=True, approved_amount=Decimal("25.00"))

        prev_jan = svc.preview_month_close(tok, "ALL", "2026-01", auto_heal_strict_state_floor=True)
        close_jan = svc.admin_close_month_and_export(
            tok,
            "ALL",
            "2026-01",
            export_dir=exp_dir,
            auto_heal_strict_state_floor=True,
            expected_seal_sha256=prev_jan["step3_projected_close"]["seal_sha256"],
        )
        for m in range(2, 13):
            svc.admin_close_month_and_export(
                tok,
                "ALL",
                f"2026-{m:02d}",
                export_dir=exp_dir,
                auto_heal_strict_state_floor=True,
            )

        w2_rows = svc.ledger.annual_w2_summary(2026)
        w2_csv = out / "w2_box12_code_l_summary.csv"
        export_w2_box12l_csv(w2_rows, 2026, w2_csv)

        closes = svc.ledger.list_period_closes()
        total_paid = sum((Decimal(r["annual_total_paid"]) for r in w2_rows), Decimal("0.00"))
        total_nontax = sum((Decimal(r["annual_nontaxable_reimbursement"]) for r in w2_rows), Decimal("0.00"))
        total_box12l = sum((Decimal(r["w2_box_12_code_l_nontaxable"]) for r in w2_rows), Decimal("0.00"))
        total_taxable = sum((Decimal(r["w2_box_1_3_5_taxable"]) for r in w2_rows), Decimal("0.00"))
        total_fica = sum((Decimal(r["employer_fica_tax"]) for r in w2_rows), Decimal("0.00"))
        penny_drift = total_paid - (total_nontax + total_taxable)

        payload = {
            "tax_year": 2026,
            "profiles": ["WEST", "EAST"],
            "months_closed": len(closes),
            "jan_preview_seal_sha256": prev_jan["step3_projected_close"]["seal_sha256"],
            "jan_posted_seal_sha256": close_jan["close"]["seal_sha256"],
            "preview_close_seal_match": (
                prev_jan["step3_projected_close"]["seal_sha256"] == close_jan["close"]["seal_sha256"]
            ),
            "penny_drift": f"{penny_drift:.2f}",
            "totals": {
                "annual_total_paid": f"{total_paid:.2f}",
                "annual_nontaxable_reimbursement": f"{total_nontax:.2f}",
                "w2_box_12_code_l_nontaxable": f"{total_box12l:.2f}",
                "w2_box_1_3_5_taxable": f"{total_taxable:.2f}",
                "employer_fica_tax": f"{total_fica:.2f}",
            },
            "employees": w2_rows,
            "w2_csv_path": str(w2_csv.resolve()),
        }

    json_path = out / "ra2_reconciliation.json"
    json_path.write_bytes(json.dumps(payload, indent=2).encode("utf-8"))

    lines = [
        "# OpenFAVR Release Acceptance #2 — Annual Payroll & W-2 Reconciliation Sign-Off",
        "",
        f"- **Tax Year:** 2026 | **Profiles:** `WEST` (`toyota_rav4_le_2026`), `EAST` (`honda_accord_lx_2026`)",
        f"- **Months Closed Sequentially:** {payload['months_closed']} / 12",
        f"- **Preview-vs-Close Seal Match (`2026-01`):** `{payload['preview_close_seal_match']}` (`{payload['jan_posted_seal_sha256']}`)",
        f"- **Penny Tie-Out Drift:** `${payload['penny_drift']}`",
        "",
        "## Fleet Totals",
        "",
        f"- Total FAVR + Strict-State Paid: `${payload['totals']['annual_total_paid']}`",
        f"- Total Nontaxable Reimbursement: `${payload['totals']['annual_nontaxable_reimbursement']}`",
        f"- Total W-2 Box 12 Code L Reportable (Excess Cases Only): `${payload['totals']['w2_box_12_code_l_nontaxable']}`",
        f"- Total W-2 Boxes 1/3/5 Taxable Wages: `${payload['totals']['w2_box_1_3_5_taxable']}`",
        f"- Total Employer FICA: `${payload['totals']['employer_fica_tax']}`",
        "",
        "## Per-Driver W-2 Reconciliation",
        "",
        "| ID | Driver | State | Sub. Miles | Total Paid | Nontaxable | Box 12 Code L | Taxable W-2 | Employer FICA |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for r in w2_rows:
        lines.append(
            f"| {r['employee_id']} | {r['employee_name']} | {r['state']} | {r['total_substantiated_miles']} | "
            f"${r['annual_total_paid']} | ${r['annual_nontaxable_reimbursement']} | ${r['w2_box_12_code_l_nontaxable']} | "
            f"${r['w2_box_1_3_5_taxable']} | ${r['employer_fica_tax']} |"
        )
    lines.extend(
        [
            "",
            "## Reviewer Sign-Off",
            "",
            "- [ ] Payroll Lead Reviewed & Approved — Name: ______________________  Date: ____________",
            "- [ ] Tax / CPA Reviewer Approved     — Name: ______________________  Date: ____________",
        ]
    )
    md_path = out / "release_acceptance_ra2_signoff.md"
    md_path.write_bytes("\n".join(lines).encode("utf-8"))

    return {
        "markdown_report": str(md_path.resolve()),
        "json_report": str(json_path.resolve()),
        "w2_csv": str(w2_csv.resolve()),
        "penny_drift": payload["penny_drift"],
        "preview_close_seal_match": payload["preview_close_seal_match"],
        "totals": payload["totals"],
    }

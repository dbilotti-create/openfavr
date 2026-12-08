"""Forensic, deterministic audit pack builder with SHA-256 provenance manifest."""

from __future__ import annotations

import csv
import io
import json
import re
import time
from decimal import Decimal
from pathlib import Path

from .calculator import calculate_fleet_rates, resolve_residual_pct, resolve_standard_auto
from .comparator import compare_programs
from .compliance import evaluate_program_compliance, reconcile_annual_payroll
from .data_loader import SnapshotStore, sha256_file
from .mileage_validator import (
    audit_mileage_logs,
    generate_section_606_form,
    generate_section_607_depreciation_statement,
)
from .models import (
    AuditPackResult,
    Employee,
    FavrProgramConfig,
    MileageTrip,
    VehicleDeclaration,
)
from .state_indemnification import simulate_state_indemnification


def _json_dumps(obj: object) -> str:
    return json.dumps(obj, indent=2, default=str, sort_keys=True) + "\n"


def build_audit_pack(
    program: FavrProgramConfig,
    employees: list[Employee],
    declarations: list[VehicleDeclaration],
    trips: list[MileageTrip],
    store: SnapshotStore,
    output_dir: Path | str,
    deterministic: bool = True,
) -> AuditPackResult:
    """Run full pipeline and emit an audit-ready, SHA-256-sealed bundle."""
    t0 = time.perf_counter()
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    decl_dir = out / "declarations"
    decl_dir.mkdir(parents=True, exist_ok=True)

    std_auto = resolve_standard_auto(program, store)
    residual_pct, residual_source = resolve_residual_pct(program, store)
    rates = calculate_fleet_rates(program, employees, store)
    mileage_audit = audit_mileage_logs(trips, employees, declarations, program)
    compliance = evaluate_program_compliance(
        program, employees, declarations, mileage_audit.by_employee, store
    )
    reconciliations = reconcile_annual_payroll(
        program, employees, rates, compliance, mileage_audit.valid_trips, store
    )
    indemnification = simulate_state_indemnification(program, employees, rates, store)
    comparison = compare_programs(
        program, employees, rates, reconciliations, indemnification, store
    )

    out_root = out.resolve()
    files_written: list[Path] = []

    def _safe_emp_token(employee_id: str) -> str:
        cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", employee_id.strip()).strip(".")
        if not cleaned or ".." in cleaned:
            raise ValueError(f"Unsafe employee_id for artifact filename: {employee_id!r}")
        return cleaned

    def write_text(rel: str, content: str) -> Path:
        target = (out_root / rel).resolve()
        if not target.is_relative_to(out_root):
            raise ValueError(f"Artifact path escapes output directory: {rel!r}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        files_written.append(target)
        return target

    # 1. Plan document
    plan_doc = (
        f"# FAVR Accountable Plan Document — {program.program_name} ({program.tax_year})\n\n"
        f"## 1. Statutory Authority\n"
        f"This Fixed and Variable Rate (FAVR) Allowance Plan is established under **IRS Revenue Procedure 2019-46 §6**, "
        f"**IRC §274(d)**, and **Treas. Reg. §1.62-2** (Accountable Plan rules).\n\n"
        f"## 2. Standard Automobile & Retention Schedule\n"
        f"- **Standard Automobile:** {std_auto.year} {std_auto.make} {std_auto.model} {std_auto.trim}\n"
        f"- **Standard Automobile Cost:** ${std_auto.msrp:,.2f} "
        f"(IRS {program.tax_year} ceiling: ${store.get_max_standard_auto_cost(program.tax_year):,.2f})\n"
        f"- **Minimum Employee Vehicle Cost (90% Rule):** ${std_auto.msrp * Decimal('0.90'):,.2f}\n"
        f"- **Retention Period:** {program.retention_years} years "
        f"(Residual: {residual_pct:.0%}, {residual_source})\n"
        f"- **Required Insurance Limits:** {program.required_insurance_limits}\n"
        f"- **Payment Cadence:** {program.payment_cadence}\n\n"
        f"## 3. Substantiation & 30/60-Day Clocks\n"
        f"- Employees must submit §6.06 vehicle declarations within **30 days** of joining or Jan 1 renewal.\n"
        f"- Contemporaneous mileage logs (date, origin, destination, business purpose, miles) must be submitted "
        f"within **60 days** of travel (Treas. Reg. §1.62-2(g)(2)(i)).\n"
        f"- Employer issues §6.07 annual depreciation statements within **30 days** of Dec 31.\n\n"
        f"## 4. Strict-State Indemnification Addendum\n"
        f"{indemnification.escape_hatch_policy_clause}\n"
    )
    write_text("plan_document.md", plan_doc)

    # 2. Methodology memo
    memo = (
        f"# Statistical & Data Methodology Memo — Snapshot `{store.snapshot_id}`\n\n"
        f"- **Snapshot Manifest SHA-256:** `{store.manifest_sha256}`\n"
        f"- **Fuel Baseline:** {store.eia_fuel['source']} (week ending {store.eia_fuel['week_ending']})\n"
        f"- **Vehicle Efficiency & MSRP:** {store.epa_vehicles_raw['source']}\n"
        f"- **Maintenance & Tires:** {store.bls_maintenance['source']}\n"
        f"- **Insurance & Territory Granularity:** {store.naic_insurance['source']}\n"
        f"  - *Honest Granularity Disclosure:* Mapped major metros use `state_doi_territory_adjusted` "
        f"(±12% uncertainty); unmapped localities use `naic_state_average` (±22% uncertainty) rather than "
        f"proprietary ZIP-level vendor quotes.\n"
        f"- **Depreciation:** {residual_source} ({residual_pct:.0%} residual over {program.retention_years} years).\n"
    )
    write_text("methodology_memo.md", memo)

    # 3. JSON artifacts
    write_text(
        "rate_schedule.json",
        _json_dumps({k: v.model_dump(mode="json") for k, v in rates.items()}),
    )
    write_text("compliance_report.json", _json_dumps(compliance.model_dump(mode="json")))
    write_text("mileage_audit.json", _json_dumps({
        "valid_trip_count": len(mileage_audit.valid_trips),
        "rejected_trip_count": len(mileage_audit.rejected_trips),
        "issues": [i.model_dump(mode="json") for i in mileage_audit.issues],
        "by_employee": {k: v.model_dump(mode="json") for k, v in mileage_audit.by_employee.items()},
    }))
    write_text("state_indemnification.json", _json_dumps(indemnification.model_dump(mode="json")))
    write_text("cfo_comparison.json", _json_dumps(comparison.model_dump(mode="json")))

    # 4. Rate schedule CSV
    rate_buf = io.StringIO()
    rate_writer = csv.writer(rate_buf, lineterminator="\n")
    rate_writer.writerow([
        "employee_id", "name", "residence", "driving_territory",
        "monthly_fixed_usd", "prorated_annual_fixed_usd", "variable_per_mile_usd",
        "effective_biz_use_pct", "insurance_granularity", "insurance_uncertainty_pct",
    ])
    for emp in employees:
        r = rates[emp.employee_id]
        b = r.breakdown
        rate_writer.writerow([
            emp.employee_id,
            emp.name,
            f"{emp.residence.city}, {emp.residence.state}",
            f"{emp.driving_territory.city}, {emp.driving_territory.state}",
            f"{b.monthly_fixed_payment:.2f}",
            f"{b.prorated_annual_fixed_payment:.2f}",
            f"{b.variable_rate_per_mile:.4f}",
            f"{b.effective_business_use_pct:.4f}",
            b.insurance_granularity,
            f"{b.insurance_uncertainty_pct:.2f}",
        ])
    write_text("rate_schedule.csv", rate_buf.getvalue())

    # 5. Payroll export CSV (Gusto/ADP/Rippling-ready)
    pay_buf = io.StringIO()
    pay_writer = csv.writer(pay_buf, lineterminator="\n")
    pay_writer.writerow([
        "employee_id", "employee_name", "favr_compliant", "substantiated_miles",
        "fixed_paid", "variable_paid", "high_mileage_paid", "total_favr_paid",
        "irs_standard_mileage_cap", "tax_free_reimbursement_non_w2",
        "taxable_high_mileage_w2", "taxable_noncompliant_excess_w2",
        "total_taxable_w2_wages", "employer_fica_tax",
    ])
    rec_map = {r.employee_id: r for r in reconciliations}
    for emp in employees:
        rec = rec_map[emp.employee_id]
        pay_writer.writerow([
            rec.employee_id,
            rec.employee_name,
            str(rec.compliant).lower(),
            f"{rec.substantiated_miles:.2f}",
            f"{rec.fixed_paid:.2f}",
            f"{rec.variable_paid:.2f}",
            f"{rec.high_mileage_paid:.2f}",
            f"{rec.total_favr_paid:.2f}",
            f"{rec.irs_standard_mileage_cap:.2f}",
            f"{rec.tax_free_reimbursement:.2f}",
            f"{rec.taxable_high_mileage_wages:.2f}",
            f"{rec.taxable_noncompliant_excess:.2f}",
            f"{rec.total_taxable_wages:.2f}",
            f"{rec.employer_fica_tax:.2f}",
        ])
    write_text("payroll_export.csv", pay_buf.getvalue())

    # 6. §6.06 & §6.07 Declarations
    decl_by_emp: dict[str, VehicleDeclaration] = {}
    for d in sorted(declarations, key=lambda x: x.submitted_date):
        decl_by_emp[d.employee_id] = d

    for emp in employees:
        safe_eid = _safe_emp_token(emp.employee_id)
        write_text(
            f"declarations/section_606_{safe_eid}.md",
            generate_section_606_form(program, emp, std_auto.msrp, decl_by_emp.get(emp.employee_id)),
        )
        write_text(
            f"declarations/section_607_{safe_eid}.md",
            generate_section_607_depreciation_statement(
                program, emp, rates[emp.employee_id], rec_map[emp.employee_id]
            ),
        )

    # 7. Seal output manifest.json
    file_hashes: dict[str, str] = {}
    for p in sorted(files_written):
        rel = p.relative_to(out).as_posix()
        file_hashes[rel] = sha256_file(p)

    manifest_payload: dict[str, object] = {
        "program_name": program.program_name,
        "tax_year": program.tax_year,
        "snapshot_id": store.snapshot_id,
        "snapshot_manifest_sha256": store.manifest_sha256,
        "deterministic": deterministic,
        "files": file_hashes,
    }
    if not deterministic:
        manifest_payload["generated_epoch_seconds"] = int(time.time())

    manifest_path = out / "manifest.json"
    manifest_path.write_text(_json_dumps(manifest_payload), encoding="utf-8")
    file_hashes["manifest.json"] = sha256_file(manifest_path)

    elapsed = round(time.perf_counter() - t0, 4)
    return AuditPackResult(
        output_dir=str(out),
        snapshot_id=store.snapshot_id,
        snapshot_manifest_sha256=store.manifest_sha256,
        files=file_hashes,
        elapsed_seconds=elapsed,
    )

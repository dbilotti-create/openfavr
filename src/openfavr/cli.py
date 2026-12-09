"""Click CLI for OpenFAVR."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import click

from .audit_pack import build_audit_pack
from .calculator import calculate_fleet_rates
from .comparator import compare_programs
from .compliance import evaluate_program_compliance, reconcile_annual_payroll
from .data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotStore
from .io_helpers import load_declarations_json, load_program_config, load_roster_csv
from .judges import run_audit_replay_judge, run_benchmark_judge, run_statutory_fuzzer_judge
from .mileage_validator import audit_mileage_logs, parse_mileage_csv
from .openratebook.judges import run_openratebook_judges
from .openratebook.serff_compiler import compile_filing_from_pdf, parse_cdi_survey_csv
from .openratebook.store import OpenRatebookStore
from .paths import resolve_demo_dir, resolve_snapshot_dir
from .state_indemnification import simulate_state_indemnification


@click.group()
def main() -> None:
    """OpenFAVR: Open-source FAVR program creator, auditor, and compliance engine."""


@main.command("init-demo")
@click.option("--out", default="demo_fleet", show_default=True, help="Destination directory for sample fleet files.")
def init_demo(out: str) -> None:
    """Copy the 10-driver multi-state demo fleet into a directory."""
    src_dir = resolve_demo_dir()
    dst = Path(out)
    dst.mkdir(parents=True, exist_ok=True)
    for item in src_dir.iterdir():
        if item.is_file():
            shutil.copy2(item, dst / item.name)
    click.echo(f"Initialized demo fleet in {dst.resolve()}")


@main.command("build")
@click.option("--config", required=True, type=click.Path(exists=True), help="Path to program.yaml")
@click.option("--roster", required=True, type=click.Path(exists=True), help="Path to roster.csv")
@click.option("--declarations", required=True, type=click.Path(exists=True), help="Path to declarations.json")
@click.option("--logs", required=True, type=click.Path(exists=True), help="Path to mileage_logs.csv")
@click.option("--out", default="build/audit_pack", show_default=True, help="Output directory for audit pack")
@click.option("--snapshot", default=str(DEFAULT_SNAPSHOT_DIR), show_default=False, help="Snapshot directory")
@click.option("--ratebook-db", default=None, required=False, type=click.Path(exists=True), help="Optional OpenRatebook SQLite DB for ZIP insurance")
def build_cmd(config: str, roster: str, declarations: str, logs: str, out: str, snapshot: str, ratebook_db: str | None) -> None:
    """Build rates, validate compliance, simulate §2802 risk, and seal an audit pack."""
    store = SnapshotStore(snapshot, ratebook_db=ratebook_db)
    program = load_program_config(config)
    employees = load_roster_csv(roster)
    decls = load_declarations_json(declarations)
    trips = parse_mileage_csv(logs)

    res = build_audit_pack(program, employees, decls, trips, store, out, deterministic=True)
    click.echo(f"Built OpenFAVR audit pack in {res.output_dir} ({len(res.files)} files) in {res.elapsed_seconds}s")
    click.echo(f"Snapshot {res.snapshot_id} SHA-256: {res.snapshot_manifest_sha256}")


@main.command("validate-logs")
@click.option("--logs", required=True, type=click.Path(exists=True), help="Path to mileage_logs.csv")
@click.option("--roster", required=True, type=click.Path(exists=True), help="Path to roster.csv")
@click.option("--config", required=True, type=click.Path(exists=True), help="Path to program.yaml")
@click.option("--declarations", required=False, type=click.Path(exists=True), help="Optional declarations.json")
def validate_logs_cmd(logs: str, roster: str, config: str, declarations: str | None) -> None:
    """Audit mileage logs against IRC §274(d), Treas. Reg. §1.62-2 (60-day rule), and odometer deltas."""
    program = load_program_config(config)
    employees = load_roster_csv(roster)
    decls = load_declarations_json(declarations) if declarations else []
    trips = parse_mileage_csv(logs)

    audit = audit_mileage_logs(trips, employees, decls, program)
    click.echo(f"Valid trips: {len(audit.valid_trips)} | Rejected trips: {len(audit.rejected_trips)} | Issues: {len(audit.issues)}")
    for issue in audit.issues:
        click.echo(f"  [{issue.severity}] {issue.employee_id} {issue.trip_id} ({issue.rule_id}): {issue.message}")


@main.command("compare")
@click.option("--config", required=True, type=click.Path(exists=True), help="Path to program.yaml")
@click.option("--roster", required=True, type=click.Path(exists=True), help="Path to roster.csv")
@click.option("--saas-monthly", default="40.00", show_default=True, help="Commercial SaaS fee per driver/month")
@click.option("--flat-monthly", default="600.00", show_default=True, help="Taxable flat car allowance per month")
def compare_cmd(config: str, roster: str, saas_monthly: str, flat_monthly: str) -> None:
    """Compare OpenFAVR vs Commercial FAVR SaaS vs IRS Standard Mileage vs Flat Allowance."""
    from decimal import Decimal

    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    program = load_program_config(config)
    employees = load_roster_csv(roster)
    rates = calculate_fleet_rates(program, employees, store)
    indem = simulate_state_indemnification(program, employees, rates, store)
    comp = compare_programs(
        program,
        employees,
        rates,
        [],
        indem,
        store,
        commercial_saas_monthly_per_driver=Decimal(saas_monthly),
        flat_allowance_monthly=Decimal(flat_monthly),
    )
    click.echo(f"CFO Program Comparison ({comp.employee_count} drivers, {comp.total_projected_business_miles:,} projected business mi)")
    for alt in comp.alternatives:
        click.echo(
            f"  - {alt.name}: Employer Total ${alt.total_employer_cost:,.2f} "
            f"(FICA ${alt.annual_employer_fica:,.2f}, SaaS ${alt.annual_saas_fee:,.2f}, Reserve ${alt.annual_true_up_reserve:,.2f})"
        )
    click.echo(f"Savings vs Flat Allowance: ${comp.savings_vs_flat_allowance:,.2f}/yr")
    click.echo(f"Savings vs Commercial SaaS: ${comp.savings_vs_commercial_saas:,.2f}/yr")


@main.command("judge")
@click.option("--trials", default=10000, show_default=True, help="Number of fuzzed rosters for Statutory Judge")
def judge_cmd(trials: int) -> None:
    """Run all three independent outside judges (Statutory Fuzzer, AAA Benchmark, Audit Replay)."""
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    j1 = run_statutory_fuzzer_judge(store, trials=trials)
    j2 = run_benchmark_judge(store)
    j3 = run_audit_replay_judge(store)

    scorecard = {
        "judge_1_statutory_fuzzer": j1,
        "judge_2_aaa_benchmark": j2,
        "judge_3_audit_replay": j3,
        "all_passed": j1["passed"] and j2["passed"] and j3["passed"],
    }
    click.echo(json.dumps(scorecard, indent=2))
    if not scorecard["all_passed"]:
        raise SystemExit(1)


@main.command("serve")
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=8000, show_default=True, type=int)
def serve_cmd(host: str, port: int) -> None:
    """Launch the local OpenFAVR Web UI."""
    import uvicorn
    from .web import app

    uvicorn.run(app, host=host, port=port)


@main.command("web")
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=8000, show_default=True, type=int)
def web_cmd(host: str, port: int) -> None:
    """Alias for `openfavr serve` launching the local OpenFAVR Web UI."""
    import uvicorn
    from .web import app

    uvicorn.run(app, host=host, port=port)


@main.group("ratebook")
def ratebook_group() -> None:
    """OpenRatebook: SERFF PDF & State DOI ZIP-level auto insurance tools."""


@ratebook_group.command("ingest-pdf")
@click.option("--pdf", required=True, type=click.Path(exists=True), help="Path to SERFF rate manual PDF")
@click.option("--db", default="build/openratebook.sqlite", show_default=True, help="SQLite store path")
def ratebook_ingest_pdf(pdf: str, db: str) -> None:
    """Parse a SERFF rate-manual PDF via PyMuPDF and load it into OpenRatebook SQLite."""
    filing = compile_filing_from_pdf(pdf, source_type="serff_pdf")
    qstore = OpenRatebookStore(db)
    inserted = qstore.upsert_compiled_filing(filing)
    click.echo(f"Ingested {filing.carrier} ({filing.serff_tracking_number}): {inserted} ZIP-class rates into {db}")


@ratebook_group.command("ingest-cdi-csv")
@click.option("--csv", "csv_path", required=True, type=click.Path(exists=True), help="Path to CA CDI survey CSV")
@click.option("--state", default="CA", show_default=True)
@click.option("--db", default="build/openratebook.sqlite", show_default=True, help="SQLite store path")
def ratebook_ingest_cdi_csv(csv_path: str, state: str, db: str) -> None:
    """Ingest a State DOI / CA CDI survey CSV into OpenRatebook SQLite."""
    from .data_loader import sha256_file

    p = Path(csv_path)
    rows = parse_cdi_survey_csv(p)
    qstore = OpenRatebookStore(db)
    count = qstore.upsert_cdi_survey_rows(rows, state=state, source_sha256=sha256_file(p))
    click.echo(f"Ingested {count} CDI survey rows for {state} into {db}")


@ratebook_group.command("lookup")
@click.option("--zip", "zip_code", required=True, help="5-digit ZIP code")
@click.option("--state", default="CA", show_default=True)
@click.option("--vehicle-class", default="compact_suv", show_default=True)
@click.option("--db", default="build/openratebook.sqlite", show_default=True)
def ratebook_lookup(zip_code: str, state: str, vehicle_class: str, db: str) -> None:
    """Look up market-share-weighted ZIP insurance rate and SERFF provenance."""
    qstore = OpenRatebookStore(db)
    res = qstore.lookup_zip(state, zip_code, vehicle_class)
    if res is None:
        click.echo(f"No OpenRatebook coverage found for {zip_code}, {state} ({vehicle_class})")
        raise SystemExit(1)
    click.echo(res.model_dump_json(indent=2))


@ratebook_group.command("judge")
def ratebook_judge_cmd() -> None:
    """Run all three OpenRatebook outside judges (PDF Exact-Match, DOI Cross-Check, Spatial & Integration)."""
    scorecard = run_openratebook_judges()
    click.echo(json.dumps(scorecard, indent=2))
    if not scorecard["all_passed"]:
        raise SystemExit(1)


@ratebook_group.command("build-ca-real")
@click.option("--raw-dir", default="data/raw_filings/CA", show_default=True, type=click.Path(exists=True))
@click.option("--db", default="build/openratebook_ca.sqlite", show_default=True)
def ratebook_build_ca_real(raw_dir: str, db: str) -> None:
    """Parse real CA SERFF PDFs, calibrate to 2026 CDI survey, and build build/openratebook_ca.sqlite."""
    from .openratebook.ca_serff_parsers import build_real_ca_openratebook_db

    res = build_real_ca_openratebook_db(raw_dir, db)
    click.echo(json.dumps(res, indent=2))


@ratebook_group.command("judge-ca-real")
@click.option("--raw-dir", default="data/raw_filings/CA", show_default=True, type=click.Path(exists=True))
def ratebook_judge_ca_real(raw_dir: str) -> None:
    """Run the real California SERFF + 2026 CDI LOOCV judge."""
    from .openratebook.judges import run_real_ca_serff_judge

    res = run_real_ca_serff_judge(raw_ca_dir=raw_dir)
    click.echo(json.dumps(res, indent=2))
    if not res["all_passed"]:
        raise SystemExit(1)


@ratebook_group.command("ingest-state-csv")
@click.option("--state", required=True, help="2-letter US state or DC code (all 50 states + DC supported)")
@click.option("--csv", "csv_path", required=True, type=click.Path(exists=True), help="Path to State DOI / SERFF CSV")
@click.option("--db", default="build/openratebook_multistate.sqlite", show_default=True)
@click.option("--origin", default="state_doi_survey", show_default=True, help="Data provenance tag")
def ratebook_ingest_state_csv(state: str, csv_path: str, db: str, origin: str) -> None:
    """Ingest State DOI or SERFF CSV rates for any US state into OpenRatebook SQLite."""
    from .openratebook.multistate import ingest_state_doi_csv

    res = ingest_state_doi_csv(state=state, csv_path=csv_path, db_path=db, data_origin=origin)
    click.echo(json.dumps(res, indent=2))


@ratebook_group.command("ingest-state-pdf")
@click.option("--state", required=True, help="2-letter US state or DC code")
@click.option("--pdf", "pdf_path", required=True, type=click.Path(exists=True), help="Path to State DOI rate comparison PDF")
@click.option("--db", default="build/openratebook_multistate.sqlite", show_default=True)
@click.option("--origin", default="state_doi_survey", show_default=True, help="Data provenance tag")
def ratebook_ingest_state_pdf(state: str, pdf_path: str, db: str, origin: str) -> None:
    """Ingest tabular State DOI rate comparison PDF rows into OpenRatebook SQLite."""
    from .openratebook.multistate import ingest_state_doi_pdf

    res = ingest_state_doi_pdf(state=state, pdf_path=pdf_path, db_path=db, data_origin=origin)
    click.echo(json.dumps(res, indent=2))


@ratebook_group.command("list-states")
def ratebook_list_states() -> None:
    """List explicit State DOI adapters (21 DOIs) and 50-state SERFF fallback coverage."""
    from .openratebook.multistate import list_supported_state_adapters

    click.echo(
        json.dumps(
            {
                "explicit_state_adapters": list_supported_state_adapters(),
                "all_50_states_plus_dc_serff_supported": True,
            },
            indent=2,
        )
    )


@ratebook_group.command("judge-multistate")
def ratebook_judge_multistate() -> None:
    """Run Outside Judge 17: 50-State Adapters, PDF Rate Tables & Top-50 Metro Coverage."""
    from .multistate_judge import run_multistate_expansion_judge

    res = run_multistate_expansion_judge()
    click.echo(json.dumps(res, indent=2))
    if not res["all_passed"]:
        raise SystemExit(1)


@ratebook_group.command("compile-carrier-pdf")
@click.option("--state", required=True, help="2-letter US state or DC code")
@click.option("--pdf", "pdf_path", required=True, type=click.Path(exists=True), help="Carrier SERFF PDF manual")
@click.option(
    "--family",
    type=click.Choice(["auto", "progressive", "geico", "state_farm", "allstate_travelers"]),
    default="auto",
    show_default=True,
)
@click.option("--db", default="build/openratebook_multistate.sqlite", show_default=True)
def ratebook_compile_carrier_pdf(state: str, pdf_path: str, family: str, db: str) -> None:
    """Parse a multi-state carrier SERFF PDF (Progressive/GEICO/State Farm/Allstate) into SQLite."""
    from .openratebook.carrier_parsers import compile_carrier_serff_pdf
    from .zip_geo import UsZipGeoIndex

    zip_geo = UsZipGeoIndex.from_snapshot_dir(DEFAULT_SNAPSHOT_DIR)
    filing = compile_carrier_serff_pdf(
        pdf_path,
        state=state,
        carrier_family=family,  # type: ignore[arg-type]
        zip_geo=zip_geo,
    )
    rstore = OpenRatebookStore(db)
    inserted = rstore.upsert_compiled_filing(filing)
    click.echo(
        json.dumps(
            {
                "state": filing.state,
                "carrier": filing.carrier,
                "serff_tracking_number": filing.serff_tracking_number,
                "rows_inserted": inserted,
                "unique_zips": len(filing.zip_to_territory),
            },
            indent=2,
        )
    )


@ratebook_group.command("build-state")
@click.option("--state", required=True, help="2-letter US state or DC code")
@click.option("--raw-dir", required=True, type=click.Path(exists=True), help="Directory containing carrier PDFs & SOURCES.md")
@click.option("--db", default="build/openratebook_multistate.sqlite", show_default=True)
@click.option("--benchmark-csv", default=None, required=False, type=click.Path(exists=True))
@click.option("--skip-sources-check", is_flag=True, default=False)
def ratebook_build_state(
    state: str,
    raw_dir: str,
    db: str,
    benchmark_csv: str | None,
    skip_sources_check: bool,
) -> None:
    """Compile a full state's SERFF carrier PDFs, build Census ZCTA neighbors, and cross-check DOI benchmarks."""
    from .openratebook.state_pipeline import compile_state_serff_directory

    res = compile_state_serff_directory(
        state=state,
        raw_dir=raw_dir,
        db_path=db,
        verify_sources_md=not skip_sources_check,
        benchmark_csv=benchmark_csv,
    )
    click.echo(json.dumps(res, indent=2))


@ratebook_group.command("judge-path-b")
def ratebook_judge_path_b() -> None:
    """Run Outside Judge 19: Path B Carrier-Family SERFF Parsers, State Pipeline & Dec-Page Calibration."""
    from .path_b_judge import run_path_b_carrier_parsers_judge

    res = run_path_b_carrier_parsers_judge()
    click.echo(json.dumps(res, indent=2))
    if not res["all_passed"]:
        raise SystemExit(1)


@ratebook_group.command("init-state")
@click.option("--state", required=True, help="2-letter US state or DC code")
@click.option("--out-dir", default=None, help="Target acquisition directory (defaults to data/raw_filings/<STATE>)")
def ratebook_init_state(state: str, out_dir: str | None) -> None:
    """Scaffold README.md, SOURCES.md, and FOIA_REQUEST.md for a state SERFF/DOI acquisition directory."""
    from .openratebook.acquisition import scaffold_state_acquisition_dir

    target = out_dir or str(Path("data/raw_filings") / state.strip().upper())
    res = scaffold_state_acquisition_dir(state, target)
    click.echo(json.dumps(res, indent=2))


@ratebook_group.command("build-multistate")
@click.option("--raw-root", default="data/raw_filings", show_default=True, type=click.Path(exists=True))
@click.option("--db", default="build/openratebook_multistate.sqlite", show_default=True)
@click.option("--allow-partial", is_flag=True, default=False, help="Exit 0 even if some state compilations fail")
def ratebook_build_multistate(raw_root: str, db: str, allow_partial: bool) -> None:
    """Compile all per-state SERFF PDF folders under raw-root into one multi-state SQLite database."""
    from .openratebook.acquisition import build_multistate_ratebook

    res = build_multistate_ratebook(raw_root, db)
    click.echo(json.dumps(res, indent=2))
    if (res.get("errors_by_state") or res.get("errors")) and not allow_partial:
        raise SystemExit(1)


@ratebook_group.command("status")
@click.option("--db", default="build/openratebook_multistate.sqlite", show_default=True, type=click.Path(exists=True))
def ratebook_status(db: str) -> None:
    """Summarize per-state filing, carrier, ZIP, and provenance coverage in an OpenRatebook DB."""
    from .openratebook.acquisition import summarize_ratebook_status

    res = summarize_ratebook_status(db)
    click.echo(json.dumps(res, indent=2))


@main.group("ledger")
def ledger_group() -> None:
    """Monthly/quarterly FAVR payroll close ledger, exports, and PDFs."""


@ledger_group.command("judge-live-ops")
def ledger_judge_live_ops() -> None:
    """Run Outside Judge 8: 50-driver, 12-state, 12-month Live-Ops Replay Judge."""
    from .live_ops_judge import run_live_ops_replay_judge

    res = run_live_ops_replay_judge()
    click.echo(json.dumps(res, indent=2))
    if not res["all_passed"]:
        raise SystemExit(1)


@ledger_group.command("export-payroll")
@click.option("--db", required=True, type=click.Path(exists=True), help="Ledger SQLite path")
@click.option("--period", required=True, help="Period YYYY-MM")
@click.option("--format", "fmt", type=click.Choice(["gusto", "adp", "rippling", "gl"]), default="gusto")
@click.option("--out", required=True, help="Output CSV path")
def ledger_export_payroll(db: str, period: str, fmt: str, out: str) -> None:
    """Export Gusto, ADP, Rippling, or balanced GL journal CSV for a closed month."""
    from .exporters import export_adp_csv, export_gl_journal_csv, export_gusto_csv, export_rippling_csv
    from .ledger import FavrLedger

    items = FavrLedger(db).get_period_line_items(period)
    if fmt == "gusto":
        export_gusto_csv(items, out)
    elif fmt == "adp":
        export_adp_csv(items, out)
    elif fmt == "rippling":
        export_rippling_csv(items, out)
    else:
        res = export_gl_journal_csv(items, period, out)
        click.echo(json.dumps(res, indent=2))
        return
    click.echo(f"Exported {fmt} CSV ({len(items)} rows) to {out}")


@ledger_group.command("export-w2")
@click.option("--db", required=True, type=click.Path(exists=True), help="Ledger SQLite path")
@click.option("--year", required=True, type=int)
@click.option("--out", required=True, help="Output W-2 Box 12L CSV path")
def ledger_export_w2(db: str, year: int, out: str) -> None:
    """Export year-end Form W-2 Box 12 Code L & Box 1/3/5 summary CSV."""
    from .exporters import export_w2_box12l_csv
    from .ledger import FavrLedger

    rows = FavrLedger(db).annual_w2_summary(year)
    export_w2_box12l_csv(rows, year, out)
    click.echo(f"Exported W-2 Box 12 Code L summary ({len(rows)} employees) to {out}")


@ledger_group.command("render-pdfs")
@click.option("--db", required=True, type=click.Path(exists=True), help="Ledger SQLite path")
@click.option("--program-id", default="MAIN", show_default=True)
@click.option("--year", required=True, type=int)
@click.option("--out", required=True, help="Output directory for PDFs")
def ledger_render_pdfs(db: str, program_id: str, year: int, out: str) -> None:
    """Render CPA Sign-Off Binder PDF and per-employee §6.07 Depreciation Statement PDFs."""
    from .ledger import FavrLedger
    from .pdf_renderer import render_cpa_signoff_binder_pdf, render_section_607_pdf

    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    ledger = FavrLedger(db)
    prog = ledger.get_program(program_id)
    w2_rows = ledger.annual_w2_summary(year)
    q941s = [ledger.quarterly_941_summary(year, q) for q in range(1, 5)]
    out_dir = Path(out)
    render_cpa_signoff_binder_pdf(prog, w2_rows, q941s, store.manifest_sha256, out_dir / f"cpa_signoff_binder_{year}.pdf")
    for w in w2_rows:
        render_section_607_pdf(prog, w, out_dir / f"section_607_{w['employee_id']}_{year}.pdf")
    click.echo(f"Rendered {len(w2_rows) + 1} PDFs into {out_dir}")


@ledger_group.command("export-erp")
@click.option("--db", required=True, type=click.Path(exists=True), help="Ledger SQLite path")
@click.option("--period", required=True, help="Period YYYY-MM")
@click.option("--format", "fmt", type=click.Choice(["qbo", "netsuite", "xero", "gl-cost-center"]), required=True)
@click.option("--out", required=True, help="Output CSV/IIF path")
def ledger_export_erp(db: str, period: str, fmt: str, out: str) -> None:
    """Export QuickBooks IIF, NetSuite CSV, Xero CSV, or Cost-Center GL journal."""
    from .crypto import PiiVault
    from .exporters import (
        export_gl_journal_by_cost_center_csv,
        export_netsuite_journal_csv,
        export_quickbooks_iif,
        export_xero_manual_journal_csv,
    )
    from .ledger import FavrLedger

    ledger = FavrLedger(db, pii_vault=PiiVault.from_env())
    items = ledger.get_period_line_items(period)
    employees = ledger.list_employees()
    if fmt == "qbo":
        res = export_quickbooks_iif(items, period, out)
    elif fmt == "netsuite":
        res = export_netsuite_journal_csv(items, employees, period, out)
    elif fmt == "xero":
        res = export_xero_manual_journal_csv(items, employees, period, out)
    else:
        res = export_gl_journal_by_cost_center_csv(items, employees, period, out)
    click.echo(json.dumps(res, indent=2))


@ledger_group.command("rollover-year")
@click.option("--db", required=True, type=click.Path(exists=True), help="Portal/Ledger SQLite path")
@click.option("--program-id", default="MAIN", show_default=True)
@click.option("--from-year", required=True, type=int)
@click.option("--to-year", required=True, type=int)
@click.option("--out", required=True, help="Output directory for §6.07 & CPA year-end pack")
def ledger_rollover_year(db: str, program_id: str, from_year: int, to_year: int, out: str) -> None:
    """Generate W-2/§6.07 year-end tax pack and issue next-year annual §6.06 renewal links."""
    from .crypto import PiiVault
    from .portal import FavrPortalService
    from .rollover import execute_year_end_rollover

    portal = FavrPortalService(db, pii_vault=PiiVault.from_env())
    res = execute_year_end_rollover(portal, program_id, from_year, to_year, out)
    click.echo(json.dumps(res, indent=2))


@main.group("portal")
def portal_group() -> None:
    """Driver self-service portal, RBAC auth, dec-page parsing, and compliance clocks."""


@portal_group.command("judge-e2e")
def portal_judge_e2e() -> None:
    """Run Outside Judge 9: Portal E2E, RBAC Red-Team, Dec-Page PDF, Clocks & Tamper Detection."""
    from .portal_judge import run_portal_e2e_judge

    res = run_portal_e2e_judge()
    click.echo(json.dumps(res, indent=2))
    if not res["all_passed"]:
        raise SystemExit(1)


@portal_group.command("bootstrap-admin")
@click.option("--db", default="build/openfavr_portal.sqlite", show_default=True)
@click.option("--email", required=True)
@click.option("--password", required=True)
@click.option("--user-id", default="U-ADMIN", show_default=True)
def portal_bootstrap_admin(db: str, email: str, password: str, user_id: str) -> None:
    """Bootstrap initial portal administrator account with scrypt password."""
    from .crypto import PiiVault
    from .portal import FavrPortalService

    svc = FavrPortalService(db, pii_vault=PiiVault.from_env())
    p = svc.auth.create_user(user_id=user_id, email=email, role="admin", password=password)
    click.echo(p.model_dump_json(indent=2))


@portal_group.command("ingest-email")
@click.option("--db", required=True, type=click.Path(exists=True))
@click.option("--eml", required=True, type=click.Path(exists=True), help="Path to RFC-5322 .eml message")
def portal_ingest_email(db: str, eml: str) -> None:
    """Ingest a driver .eml message (MileIQ/Stride CSV or dec-page PDF attachment) via capability token."""
    from .crypto import PiiVault
    from .portal import FavrPortalService

    svc = FavrPortalService(db, pii_vault=PiiVault.from_env())
    res = svc.ingest_inbound_email(Path(eml).read_bytes())
    click.echo(json.dumps(res, indent=2))


@main.group("xray")
def xray_group() -> None:
    """Move 37: Zero-InfoSec CFO Shadow Audit (Flat Allowance / Vendor Rate Replay)."""


@xray_group.command("run")
@click.option("--csv", "csv_path", required=True, type=click.Path(exists=True), help="Existing allowance or vendor rate CSV")
@click.option("--mode", type=click.Choice(["flat_allowance", "commercial_vendor"]), default="flat_allowance", show_default=True)
@click.option("--out", default="build/xray_cutover", show_default=True, help="Output directory for Board Brief & cutover pack")
@click.option("--logs", "logs_path", default=None, required=False, type=click.Path(exists=True), help="Optional historical mileage logs CSV for IRS bomb scan")
@click.option("--ratebook-db", default=None, required=False, type=click.Path(exists=True), help="Optional OpenRatebook SQLite DB")
@click.option("--vendor-name", default=None, help="Display name of incumbent vendor or allowance program")
def xray_run_cmd(
    csv_path: str,
    mode: str,
    out: str,
    logs_path: str | None,
    ratebook_db: str | None,
    vendor_name: str | None,
) -> None:
    """Run 60-second CFO Shadow X-Ray and export Board Switching Brief PDF + ready-to-launch configs."""
    from .crypto import PiiVault
    from .xray import export_xray_cutover_pack, run_shadow_xray

    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR, ratebook_db=ratebook_db)
    report = run_shadow_xray(
        fleet_csv=Path(csv_path),
        mode="commercial_vendor" if mode == "commercial_vendor" else "flat_allowance",
        store=store,
        mileage_logs_csv=Path(logs_path) if logs_path else None,
        vendor_name=vendor_name,
    )
    exported = export_xray_cutover_pack(
        report,
        store=store,
        output_dir=out,
        pii_encryption_enabled=PiiVault.from_env() is not None,
    )
    click.echo(json.dumps(exported, indent=2))


@xray_group.command("judge")
def xray_judge_cmd() -> None:
    """Run Outside Judge 11: Move 37 X-Ray, Zero-Login Driver Actions, Self-Healing §2802 & Production Security."""
    from .move37_judge import run_move37_and_frictionless_judge

    res = run_move37_and_frictionless_judge()
    click.echo(json.dumps(res, indent=2))
    if not res["all_passed"]:
        raise SystemExit(1)


@main.command("refresh-data")
@click.option("--base-snapshot", default=str(DEFAULT_SNAPSHOT_DIR), help="Base snapshot directory")
@click.option("--out", required=True, help="Target snapshot directory (e.g. data/snapshots/2027-q1)")
@click.option("--snapshot-id", required=True, help="New snapshot identifier (e.g. 2027-q1)")
@click.option("--live/--offline", default=False, help="Fetch live EIA/BLS updates when True")
@click.option("--eia-api-key", envvar="EIA_API_KEY", default=None, help="EIA API v2 key")
@click.option("--bls-api-key", envvar="BLS_API_KEY", default=None, help="Optional BLS Public API v2 registration key")
def refresh_data_cmd(
    base_snapshot: str,
    out: str,
    snapshot_id: str,
    live: bool,
    eia_api_key: str | None,
    bls_api_key: str | None,
) -> None:
    """Create a new SHA-256 sealed quarterly public data snapshot (offline clone or live EIA/BLS refresh)."""
    from .refresh import build_quarterly_snapshot

    res = build_quarterly_snapshot(
        base_snapshot_dir=base_snapshot,
        target_snapshot_dir=out,
        snapshot_id=snapshot_id,
        eia_api_key=eia_api_key,
        bls_api_key=bls_api_key,
        live=live,
    )
    click.echo(json.dumps(res, indent=2))


@main.command("signoff-pack")
@click.option("--config", required=True, type=click.Path(exists=True), help="Path to program.yaml")
@click.option("--roster", required=True, type=click.Path(exists=True), help="Path to roster.csv")
@click.option("--out", default="build/signoff_pack", show_default=True, help="Output directory")
@click.option("--snapshot", default=str(DEFAULT_SNAPSHOT_DIR), help="Snapshot directory")
@click.option("--ratebook-db", default=None, required=False, type=click.Path(exists=True), help="Optional OpenRatebook SQLite DB")
def signoff_pack_cmd(
    config: str,
    roster: str,
    out: str,
    snapshot: str,
    ratebook_db: str | None,
) -> None:
    """Generate CPA & Employment Counsel Pre-Launch Sign-Off Binder PDF and checklist JSON."""
    from .crypto import PiiVault
    from .signoff_pack import build_prelaunch_signoff_pack

    store = SnapshotStore(snapshot, ratebook_db=ratebook_db)
    program = load_program_config(config)
    employees = load_roster_csv(roster)
    res = build_prelaunch_signoff_pack(
        program=program,
        employees=employees,
        store=store,
        output_dir=out,
        pii_encryption_enabled=PiiVault.from_env() is not None,
    )
    click.echo(json.dumps(res, indent=2))


@main.group("deploy")
def deploy_group() -> None:
    """Self-hosting key generation, readiness, and Rung 3 enterprise verification."""


@deploy_group.command("generate-pii-key")
def deploy_generate_pii_key() -> None:
    """Generate a random 256-bit AES-GCM key for OPENFAVR_PII_KEY."""
    from .crypto import PiiVault

    click.echo(PiiVault.generate_key())


@deploy_group.command("judge-rung3")
def deploy_judge_rung3() -> None:
    """Run Outside Judge 10: PII Encryption, Snapshot Refresh, Multi-State DOI, CPA Binder & Self-Hosting."""
    from .rung3_judge import run_rung3_enterprise_judge

    res = run_rung3_enterprise_judge()
    click.echo(json.dumps(res, indent=2))
    if not res["all_passed"]:
        raise SystemExit(1)


@deploy_group.command("backup")
@click.option("--db", required=True, type=click.Path(exists=True), help="Source SQLite DB path")
@click.option("--out", required=True, help="Backup directory")
def deploy_backup_cmd(db: str, out: str) -> None:
    """Create a consistent, optionally encrypted SQLite backup with SHA-256 manifest."""
    from .backup import create_verified_backup
    from .crypto import PiiVault

    res = create_verified_backup(db, out, pii_vault=PiiVault.from_env())
    click.echo(json.dumps(res, indent=2))


@deploy_group.command("restore")
@click.option("--backup-dir", required=True, type=click.Path(exists=True), help="Backup directory")
@click.option("--target-db", required=True, help="Destination restored SQLite DB path")
@click.option("--export-dir", default=None, help="Optional destination directory for restored export artifacts")
def deploy_restore_cmd(backup_dir: str, target_db: str, export_dir: str | None) -> None:
    """Verify SHA-256 checksums, decrypt if needed, and restore SQLite DB + export artifacts."""
    from .backup import restore_verified_backup
    from .crypto import PiiVault

    res = restore_verified_backup(
        backup_dir, target_db, pii_vault=PiiVault.from_env(), restore_export_dir=export_dir
    )
    click.echo(json.dumps(res, indent=2))


@deploy_group.command("retention-purge")
@click.option("--db", required=True, type=click.Path(exists=True), help="SQLite DB path")
@click.option("--as-of", default=None, help="Reference ISO date (defaults to today)")
@click.option("--min-retention-years", default=7, show_default=True, type=int)
def deploy_retention_purge_cmd(db: str, as_of: str | None, min_retention_years: int) -> None:
    """Anonymize separated employee PII strictly older than 7-year IRS retention floor."""
    from datetime import date as dt_date
    from .auth import AuthStore
    from .backup import purge_expired_pii
    from .crypto import PiiVault
    from .ledger import FavrLedger

    vault = PiiVault.from_env()
    ref_dt = dt_date.fromisoformat(as_of) if as_of else dt_date.today()
    res = purge_expired_pii(FavrLedger(db, pii_vault=vault), AuthStore(db), ref_dt, min_retention_years)
    click.echo(json.dumps(res, indent=2))


@deploy_group.command("acceptance-report")
@click.option("--out", default="build/acceptance_report", show_default=True, help="Output directory for RA-2 reconciliation binder")
def deploy_acceptance_report_cmd(out: str) -> None:
    """Generate auditor-ready Release Acceptance #2 payroll & W-2 Box 12L sign-off report."""
    from .acceptance_report import generate_ra2_signoff_report

    res = generate_ra2_signoff_report(out)
    click.echo(json.dumps(res, indent=2))


@deploy_group.command("judge-enterprise-full")
def deploy_judge_enterprise_full() -> None:
    """Run Outside Judges 12, 13 & 14 (Phases 5-7 Full Workflows, ERP/Rollover & Backups/Retention)."""
    from .enterprise_judges import run_enterprise_judges_12_13_14

    res = run_enterprise_judges_12_13_14()
    click.echo(json.dumps(res, indent=2))
    if not res["all_passed"]:
        raise SystemExit(1)


@deploy_group.command("judge-operability")
def deploy_judge_operability() -> None:
    """Run Outside Judge 15: Turnkey Self-Hosting Operability (Setup Wizard, Dossier, Signed URLs, Worker & S3)."""
    from .operability_judge import run_operability_judge

    res = run_operability_judge()
    click.echo(json.dumps(res, indent=2))
    if not res["all_passed"]:
        raise SystemExit(1)


@deploy_group.command("judge-m3-m4")
def deploy_judge_m3_m4() -> None:
    """Run Outside Judge 16: Formula CFO .xlsx Model, Vision OCR, Playbooks & Docs."""
    from .m3_m4_judge import run_m3_m4_judge

    res = run_m3_m4_judge()
    click.echo(json.dumps(res, indent=2))
    if not res["all_passed"]:
        raise SystemExit(1)


@deploy_group.command("migrate")
@click.option("--db", default="", help="SQLite DB path or PostgreSQL DSN (defaults to DATABASE_URL, OPENFAVR_PORTAL_DB, or build/openfavr_portal.sqlite)")
@click.option("--revision", default="head", show_default=True, help="Target Alembic revision (e.g., head or base)")
def deploy_migrate_cmd(db: str, revision: str) -> None:
    """Run versioned Alembic schema migrations against SQLite or PostgreSQL."""
    import os
    from .db import get_alembic_current_revision, redact_credentials_from_text, run_alembic_migrations

    target = (
        db.strip()
        or os.environ.get("DATABASE_URL", "").strip()
        or os.environ.get("OPENFAVR_PORTAL_DB", "").strip()
        or "build/openfavr_portal.sqlite"
    )
    try:
        redacted_url = run_alembic_migrations(target, revision=revision)
        current_rev = get_alembic_current_revision(target)
    except Exception as exc:
        click.echo(f"Migration error: {redact_credentials_from_text(str(exc), target)}", err=True)
        raise SystemExit(1) from None
    click.echo(
        json.dumps(
            {
                "sqlalchemy_url": redacted_url,
                "revision": revision,
                "current_revision": current_rev,
            },
            indent=2,
        )
    )


@deploy_group.command("judge-v030")
@click.option("--postgres-url", default="", help="Optional PostgreSQL DSN (defaults to OPENFAVR_TEST_POSTGRES_URL)")
@click.option("--trials", default=100000, show_default=True, type=int, help="Number of 36-month Judge 23 fuzzer trajectories")
def deploy_judge_v030_cmd(postgres_url: str, trials: int) -> None:
    """Run OpenFAVR v0.3.0 Outside Judges 20, 21, and 23."""
    from .multiyear_judge import run_judge_23_multiyear_fuzzer
    from .v030_judges import run_judge_20_dual_engine_postgres_parity, run_judge_21_vin_and_hris_idempotency

    j20 = run_judge_20_dual_engine_postgres_parity(postgres_url=postgres_url.strip() or None)
    j21 = run_judge_21_vin_and_hris_idempotency()
    j23 = run_judge_23_multiyear_fuzzer(trials=trials)
    out = {
        "judge_20_dual_engine_postgres_parity": j20,
        "judge_21_vin_and_hris_idempotency": j21,
        "judge_23_multiyear_fuzzer": j23,
        "all_passed": bool(j20["all_passed"] and j21["all_passed"] and j23["all_passed"]),
    }
    click.echo(json.dumps(out, indent=2))
    if not out["all_passed"]:
        raise SystemExit(1)


@main.group("vin")
def vin_group() -> None:
    """Zero-key NHTSA vPIC VIN decoding and vehicle catalog lookup."""


@vin_group.command("decode")
@click.argument("vin")
@click.option("--db", default="build/openfavr_portal.sqlite", show_default=True, help="SQLite DB or PostgreSQL DSN for vin_decode_cache")
def vin_decode_cmd(vin: str, db: str) -> None:
    """Decode a 17-character VIN via NHTSA vPIC (or local cache) and match EPA catalog MSRP."""
    from .vin_decoder import NhtsaVpicClient

    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    client = NhtsaVpicClient(db)
    res = client.decode_vin(vin, store=store)
    click.echo(json.dumps(res.model_dump(mode="json"), indent=2, default=str))


@main.group("playbooks")
def playbooks_group() -> None:
    """List and inspect shareable FAVR fleet policy playbooks."""


@playbooks_group.command("list")
def playbooks_list_cmd() -> None:
    """List pre-built FAVR policy playbooks and IRS audit checklists."""
    from .playbooks import list_playbook_checklists, list_playbooks

    click.echo(json.dumps({"playbooks": list_playbooks(), "checklists": list_playbook_checklists()}, indent=2))


@playbooks_group.command("show")
@click.argument("playbook_id")
def playbooks_show_cmd(playbook_id: str) -> None:
    """Show a fleet policy playbook validated against the active 2026 data snapshot."""
    from .playbooks import load_playbook

    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    loaded = load_playbook(playbook_id, store=store)
    out = {k: v for k, v in loaded.items() if not k.startswith("_")}
    click.echo(json.dumps(out, indent=2))


@main.group("zip")
def zip_group() -> None:
    """Full-US 41,700-ZIP Census ZCTA, OMB CBSA, and local sales tax tools."""


@zip_group.command("lookup")
@click.argument("zip_code")
@click.option("--neighbors", default=5, show_default=True, type=int)
def zip_lookup_cmd(zip_code: str, neighbors: int) -> None:
    """Look up Census ZCTA, OMB CBSA relativity, local sales tax, and nearest ZCTAs for any US ZIP."""
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    info = store.get_zip_geo_info(zip_code)
    if info is None or store.zip_geo is None:
        click.echo(f"US ZIP not found: {zip_code}")
        raise SystemExit(1)
    payload = {**info, "nearest_zctas": store.zip_geo.nearest_zctas(zip_code, k=neighbors)}
    click.echo(json.dumps(payload, indent=2))


@zip_group.command("build-census-backbone")
@click.option("--snapshot", default=str(DEFAULT_SNAPSHOT_DIR), show_default=True)
@click.option("--cache", default="build/census_cache", show_default=True)
def zip_build_census_cmd(snapshot: str, cache: str) -> None:
    """Download official Census ZCTA Gazetteer & OMB CBSA files and seal snapshot artifacts."""
    from .zip_geo import build_us_zip_cbsa_snapshot

    res = build_us_zip_cbsa_snapshot(snapshot, cache_dir=cache)
    click.echo(json.dumps(res, indent=2))


@zip_group.command("judge")
def zip_judge_cmd() -> None:
    """Run Outside Judge 18: 33k+ Census ZCTA, 51-Jurisdiction CBSA & Local Sales Tax Backbone."""
    from .zip_geo_judge import run_zip_geo_backbone_judge

    res = run_zip_geo_backbone_judge()
    click.echo(json.dumps(res, indent=2))
    if not res["all_passed"]:
        raise SystemExit(1)


@main.command("worker")
@click.option("--db", default="", help="SQLite DB path or PostgreSQL DSN (defaults to DATABASE_URL -> OPENFAVR_PORTAL_DB -> build/openfavr_portal.sqlite)")
@click.option("--program-id", default="MAIN", show_default=True)
@click.option("--once", is_flag=True, default=False, help="Run a single worker cycle and exit")
@click.option("--interval", default=3600, show_default=True, type=int, help="Seconds between cycles when looping")
@click.option("--setup-retry-interval", default=None, type=int, help="Seconds between retries while waiting for setup (defaults to OPENFAVR_WORKER_SETUP_RETRY_SECONDS or 5)")
@click.option("--as-of-date", default="", help="Optional evaluation date YYYY-MM-DD (defaults to today)")
@click.option("--admin-email", multiple=True, help="Optional admin alert recipient override")
@click.option("--enable-autonomous-preclose", is_flag=True, default=False, help="Run T-5d pre-close & targeted nudges automatically (or set OPENFAVR_WORKER_AUTONOMOUS_PRECLOSE=true)")
@click.option("--reserve-budget", default="", help="Max strict-state reserve USD (defaults to OPENFAVR_WORKER_RESERVE_BUDGET or 500.00)")
@click.option("--base-url", default="", help="Portal base URL for 1-tap driver links (defaults to OPENFAVR_BASE_URL or http://localhost:8000)")
@click.option("--enable-tsa-anchoring", is_flag=True, default=False, help="Export & RFC 3161 timestamp audit bundle (or set OPENFAVR_WORKER_TSA_ANCHORING=true)")
@click.option("--tsa-url", default="", help="External RFC 3161 TSA URL (defaults to OPENFAVR_TSA_URL)")
@click.option("--bundle-out-dir", default="", help="Bundle output directory (defaults to OPENFAVR_BUNDLE_OUT_DIR or DB dir)")
def worker_cmd(
    db: str,
    program_id: str,
    once: bool,
    interval: int,
    setup_retry_interval: int | None,
    as_of_date: str,
    admin_email: tuple[str, ...],
    enable_autonomous_preclose: bool,
    reserve_budget: str,
    base_url: str,
    enable_tsa_anchoring: bool,
    tsa_url: str,
    bundle_out_dir: str,
) -> None:
    """Run scheduled compliance clock sweeps, snapshot age checks, IMAP ingestion, T-5 pre-close, and TSA anchoring."""
    import os
    from datetime import date
    from decimal import Decimal
    from .db import redact_credentials_from_text
    from .worker import _resolve_worker_db_target, run_worker_cycle, run_worker_loop

    def _env_bool(name: str) -> bool:
        return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}

    admins = list(admin_email) if admin_email else None
    snap_dir = resolve_snapshot_dir()
    ref_date = date.fromisoformat(as_of_date.strip()) if as_of_date.strip() else None
    retry_sec = (
        setup_retry_interval
        if setup_retry_interval is not None
        else int(os.environ.get("OPENFAVR_WORKER_SETUP_RETRY_SECONDS", "5").strip() or "5")
    )
    preclose_flag = enable_autonomous_preclose or _env_bool("OPENFAVR_WORKER_AUTONOMOUS_PRECLOSE")
    reserve_dec = Decimal(reserve_budget.strip() or os.environ.get("OPENFAVR_WORKER_RESERVE_BUDGET", "500.00").strip() or "500.00")
    eff_base_url = base_url.strip() or os.environ.get("OPENFAVR_BASE_URL", "http://localhost:8000").strip() or "http://localhost:8000"
    tsa_flag = enable_tsa_anchoring or _env_bool("OPENFAVR_WORKER_TSA_ANCHORING")
    eff_tsa_url = tsa_url.strip() or os.environ.get("OPENFAVR_TSA_URL", "").strip() or None
    eff_bundle_dir = bundle_out_dir.strip() or os.environ.get("OPENFAVR_BUNDLE_OUT_DIR", "").strip() or None
    raw_target = _resolve_worker_db_target(db.strip() or None)

    try:
        if once:
            res = run_worker_cycle(
                db_path=db.strip() or None,
                program_id=program_id,
                as_of_date=ref_date,
                snapshot_dir=snap_dir,
                admin_emails=admins,
                enable_autonomous_preclose=preclose_flag,
                reserve_budget_usd=reserve_dec,
                base_url=eff_base_url,
                enable_tsa_anchoring=tsa_flag,
                tsa_url=eff_tsa_url,
                bundle_out_dir=eff_bundle_dir,
            )
            click.echo(json.dumps(res, indent=2))
            return
        run_worker_loop(
            interval_seconds=interval,
            setup_retry_seconds=retry_sec,
            db_path=db.strip() or None,
            program_id=program_id,
            as_of_date=ref_date,
            snapshot_dir=snap_dir,
            admin_emails=admins,
            enable_autonomous_preclose=preclose_flag,
            reserve_budget_usd=reserve_dec,
            base_url=eff_base_url,
            enable_tsa_anchoring=tsa_flag,
            tsa_url=eff_tsa_url,
            bundle_out_dir=eff_bundle_dir,
        )
    except Exception as exc:
        click.echo(f"Worker error: {redact_credentials_from_text(str(exc), raw_target)}", err=True)
        raise SystemExit(1) from None


@main.group("autonomous")
def autonomous_group() -> None:
    """Rung 2 autonomous T-5d pre-close, strict-state drift, and post-paycheck reconciliation."""


@autonomous_group.command("preclose")
@click.option("--db", default="build/openfavr_portal.sqlite", show_default=True)
@click.option("--program-id", default="MAIN", show_default=True)
@click.option("--period", required=True, help="Closing period YYYY-MM")
@click.option("--as-of", default=None, help="Evaluation date YYYY-MM-DD")
@click.option("--reserve-budget", default="500.00", show_default=True, help="Max strict-state reserve USD")
def autonomous_preclose_cmd(db: str, program_id: str, period: str, as_of: str | None, reserve_budget: str) -> None:
    """Run T-5d pre-close dry-run, issue targeted driver nudges, and evaluate exceptions."""
    from datetime import date
    from decimal import Decimal
    from .autonomous_close import run_preclose_t5_dry_run
    from .portal import FavrPortalService

    svc = FavrPortalService(db)
    ref = date.fromisoformat(as_of) if as_of else None
    res = run_preclose_t5_dry_run(
        svc,
        None,
        period,
        as_of_date=ref,
        program_id=program_id,
        reserve_budget_usd=Decimal(reserve_budget),
        actor_user_id="cli_autonomous",
        actor_role="payroll",
    )
    click.echo(json.dumps(res, indent=2))


@autonomous_group.command("drift")
@click.option("--db", default="build/openfavr_portal.sqlite", show_default=True)
@click.option("--program-id", default="MAIN", show_default=True)
@click.option("--as-of", default=None, help="Evaluation date YYYY-MM-DD")
@click.option("--threshold", default="0.10", show_default=True, help="Relative drift threshold (0.10 = 10%)")
def autonomous_drift_cmd(db: str, program_id: str, as_of: str | None, threshold: str) -> None:
    """Compare Dec-Page annualized insurance premiums against OpenRatebook predictions."""
    from datetime import date
    from decimal import Decimal
    from .drift import evaluate_empirical_insurance_drift
    from .portal import FavrPortalService

    svc = FavrPortalService(db)
    store = svc._store(program_id=program_id)
    rep = evaluate_empirical_insurance_drift(
        svc.ledger,
        program_id,
        store,
        as_of_date=date.fromisoformat(as_of) if as_of else None,
        drift_threshold_pct=Decimal(threshold),
    )
    click.echo(json.dumps(rep.model_dump(mode="json"), indent=2))


@autonomous_group.command("reconcile")
@click.option("--db", default="build/openfavr_portal.sqlite", show_default=True)
@click.option("--period", required=True, help="Sealed close period YYYY-MM")
@click.option("--provider", default="gusto", show_default=True)
@click.option("--payouts-csv", required=True, type=click.Path(exists=True), help="Paid payroll disbursement CSV")
@click.option("--batch-ref", default="", show_default=True)
def autonomous_reconcile_cmd(db: str, period: str, provider: str, payouts_csv: str, batch_ref: str) -> None:
    """Tie out post-paycheck payroll disbursement totals against sealed period line items."""
    from pathlib import Path
    from .autonomous_close import reconcile_post_paycheck_batch
    from .portal import FavrPortalService

    svc = FavrPortalService(db)
    admins = [u for u in svc.auth.list_users() if u["role"] in {"admin", "payroll"} and u["active"]]
    if not admins:
        raise click.ClickException("No active admin or payroll user found to authorize reconciliation.")
    ml = svc.auth.issue_magic_link(admins[0]["email"])
    tok, _ = svc.auth.exchange_magic_link(ml)
    res = reconcile_post_paycheck_batch(
        svc,
        f"Bearer {tok}",
        period,
        provider,
        Path(payouts_csv).read_text(encoding="utf-8"),
        batch_ref=batch_ref,
    )
    click.echo(json.dumps(res, indent=2))


@main.command("verify-bundle")
@click.argument("bundle_dir", type=click.Path(exists=True))
@click.option("--tsa-cert", default=None, type=click.Path(exists=True), help="Pinned TSA X.509 PEM certificate")
@click.option("--ca-bundle", default=None, type=click.Path(exists=True), help="PEM CA trust bundle for verifying TSA certificate chain")
@click.option("--snapshot-dir", default=None, type=click.Path(exists=True), help="Local immutable snapshot dir to cross-check")
@click.option("--tax-year", default=None, type=int, help="Expected tax year scope to enforce")
@click.option("--program-id", default=None, help="Expected program_id scope to enforce")
def verify_bundle_cmd(
    bundle_dir: str,
    tsa_cert: str | None,
    ca_bundle: str | None,
    snapshot_dir: str | None,
    tax_year: int | None,
    program_id: str | None,
) -> None:
    """Zero-DB offline cryptographic verifier for sealed Rung-3 OpenFAVR audit bundles."""
    from pathlib import Path
    from .offline_verifier import verify_self_proving_bundle

    trust_pem = Path(tsa_cert).read_text(encoding="ascii") if tsa_cert else None
    ca_pem = Path(ca_bundle).read_text(encoding="utf-8") if ca_bundle else None
    res = verify_self_proving_bundle(
        bundle_dir,
        trusted_tsa_cert_pem=trust_pem,
        ca_bundle_pem=ca_pem,
        snapshot_dir=snapshot_dir,
        expected_tax_year=tax_year,
        expected_program_id=program_id,
    )
    click.echo(json.dumps(res, indent=2))
    if not res["verified"]:
        raise SystemExit(1)


@main.group("audit")
def audit_group() -> None:
    """Rung 3 self-proving RFC 3161 TSA Merkle anchoring and tamper verification."""


@audit_group.command("anchor-tsa")
@click.option("--db", default="build/openfavr_portal.sqlite", show_default=True)
@click.option("--program-id", default="MAIN", show_default=True)
@click.option("--tax-year", default=2026, show_default=True, type=int)
@click.option("--out-dir", default="build/self_proving_bundle", show_default=True)
@click.option("--tsa-url", default=None, help="Optional RFC 3161 TSA endpoint (e.g. http://timestamp.digicert.com)")
def audit_anchor_tsa_cmd(db: str, program_id: str, tax_year: int, out_dir: str, tsa_url: str | None) -> None:
    """Export a zero-DB self-proving bundle anchored via RFC 6962 Merkle tree + RFC 3161 TSA."""
    from .offline_verifier import export_self_proving_bundle
    from .portal import FavrPortalService

    svc = FavrPortalService(db)
    res = export_self_proving_bundle(
        svc,
        None,
        program_id=program_id,
        tax_year=tax_year,
        output_dir=out_dir,
        tsa_url=tsa_url,
        actor_user_id="cli_audit_anchor",
        actor_role="auditor",
    )
    click.echo(json.dumps(res, indent=2))


@audit_group.command("judge-24")
def audit_judge_24_cmd() -> None:
    """Run Outside Judge 24: Zero-DB Offline Verifier & Adversarial Tamper Lab."""
    from .judge_24_tamper_lab import run_judge_24_offline_verifier_tamper_lab

    res = run_judge_24_offline_verifier_tamper_lab()
    click.echo(json.dumps(res, indent=2))
    if not res["all_passed"]:
        raise SystemExit(1)


@audit_group.command("build-passport")
@click.argument("bundle_dir", type=click.Path(exists=True))
@click.option("--out", default=None, type=click.Path(), help="Optional output HTML path (defaults to <bundle_dir>/audit_passport.html)")
def audit_build_passport_cmd(bundle_dir: str, out: str | None) -> None:
    """Render a zero-dependency single-file WebCrypto audit_passport.html from a sealed bundle."""
    from pathlib import Path
    from .audit_passport import build_audit_passport_html

    dest = build_audit_passport_html(bundle_dir, out_path=Path(out) if out else None)
    click.echo(json.dumps({"bundle_dir": str(Path(bundle_dir).resolve()), "passport_html": str(dest.resolve())}, indent=2))


@main.group("calendar")
def calendar_group() -> None:
    """Move 37: Zero-spyware calendar-derived .ics IRC §274(d) trip harvester."""


@calendar_group.command("harvest")
@click.argument("ics_file", type=click.Path(exists=True))
@click.option("--home-zip", required=True, help="Driver 5-digit residence ZIP code (Rev. Rul. 99-7 home anchor)")
@click.option("--regular-office-zip", default="", help="Optional regular office ZIP (leaves qualifying home-office mode when empty)")
@click.option("--employee-id", default="EMP001", show_default=True)
@click.option("--out-csv", default=None, type=click.Path(), help="Optional output CSV path for selected default business trips")
def calendar_harvest_cmd(
    ics_file: str,
    home_zip: str,
    regular_office_zip: str,
    employee_id: str,
    out_csv: str | None,
) -> None:
    """Extract IRS §274(d) business trip candidates from an .ics calendar feed using ZCTA centroids x 1.22."""
    from pathlib import Path
    from .calendar_harvester import harvest_ics_trips, harvested_trips_to_csv
    from .data_loader import SnapshotStore

    store = SnapshotStore(resolve_snapshot_dir())
    ics_text = Path(ics_file).read_text(encoding="utf-8")
    res = harvest_ics_trips(
        ics_text,
        employee_id=employee_id,
        home_zip=home_zip,
        regular_office_zip=regular_office_zip.strip() or None,
        zip_geo=store.zip_geo,
    )
    if out_csv:
        selected = [c for c in res["candidates"] if c["selected_by_default"]]
        csv_text = harvested_trips_to_csv(selected, employee_id=employee_id)
        out_p = Path(out_csv)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(csv_text, encoding="utf-8")
        res["out_csv"] = str(out_p.resolve())
    click.echo(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()

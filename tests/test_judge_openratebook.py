"""Outside Judges 4, 5, and 6 for OpenRatebook (PDF Exact-Match, DOI Cross-Check, Spatial & Integration)."""

from __future__ import annotations

from pathlib import Path

from click.testing import CliRunner

from openfavr.cli import main as cli_main
from openfavr.openratebook.judges import run_openratebook_judges
from openfavr.openratebook.serff_compiler import parse_cdi_survey_csv
from openfavr.openratebook.store import OpenRatebookStore


def test_openratebook_judges_4_5_6(tmp_path: Path) -> None:
    scorecard = run_openratebook_judges(work_dir=tmp_path)
    j4 = scorecard["judge_4_filing_exact_match"]
    j5 = scorecard["judge_5_state_doi_cross_check"]
    j6 = scorecard["judge_6_spatial_and_integration"]

    print(
        f"\n[Judge 4 PDF Exact-Match] filings={j4['filings_parsed_from_pdf']}, "
        f"worked_examples={j4['worked_examples_verified']}, passed={j4['passed']}"
    )
    print(
        f"[Judge 5 DOI Cross-Check] matched_zips={j5['matched_zip_count']}, "
        f"pearson_r={j5['pearson_r']}, median_ape={j5['median_ape_pct']}%, passed={j5['passed']}"
    )
    print(
        f"[Judge 6 Spatial & Integration] clean_zips={j6['clean_zips_checked']}, "
        f"pobox_fallback={j6['pobox_fallback_ok']}, openfavr_integration={j6['openfavr_integration_ok']}, "
        f"ocr_fault_caught={j6['ocr_fault_caught']}, passed={j6['passed']}"
    )

    assert j4["passed"] is True
    assert j5["pearson_r"] >= 0.90
    assert j5["median_ape_pct"] <= 5.0
    assert j5["passed"] is True
    assert j6["passed"] is True
    assert scorecard["all_passed"] is True


def test_cdi_survey_csv_ingestion_and_ratebook_cli(tmp_path: Path) -> None:
    csv_text = (
        "zip_code,carrier,vehicle_class,annual_premium,territory_code,market_share_weight,effective_date\n"
        "94107,SurveyCarrierA,compact_suv,2410.00,SF1,0.60,2026-07-01\n"
        "94107,SurveyCarrierB,compact_suv,2290.00,SF1,0.40,2026-07-01\n"
    )
    csv_file = tmp_path / "cdi.csv"
    csv_file.write_text(csv_text, encoding="utf-8")
    db_file = tmp_path / "q.sqlite"

    rows = parse_cdi_survey_csv(csv_file)
    assert len(rows) == 2

    runner = CliRunner()
    res_in = runner.invoke(cli_main, [
        "ratebook", "ingest-cdi-csv",
        "--csv", str(csv_file),
        "--state", "CA",
        "--db", str(db_file),
    ])
    assert res_in.exit_code == 0, res_in.output

    res_lk = runner.invoke(cli_main, [
        "ratebook", "lookup",
        "--zip", "94107",
        "--state", "CA",
        "--vehicle-class", "compact_suv",
        "--db", str(db_file),
    ])
    assert res_lk.exit_code == 0, res_lk.output
    assert '"annual_premium": "2362.00"' in res_lk.output
    assert '"granularity": "serff_zip_filed"' in res_lk.output

    qstore = OpenRatebookStore(db_file)
    assert len(qstore.list_filings("CA")) == 2

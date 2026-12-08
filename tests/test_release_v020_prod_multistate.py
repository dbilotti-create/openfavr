"""Release v0.2.0 Tests: Prod Compose Hardening, Multi-State SERFF/County-ZIP & RA-2 Sign-Off."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

from click.testing import CliRunner
import yaml

from openfavr.acceptance_report import generate_ra2_signoff_report
from openfavr.cli import main as cli_main
from openfavr.openratebook.acquisition import (
    STATE_ACQUISITION_PLAYBOOKS,
    build_multistate_ratebook,
    scaffold_state_acquisition_dir,
    summarize_ratebook_status,
)
from openfavr.openratebook.carrier_parsers import render_carrier_serff_fixture_pdf
from openfavr.openratebook.multistate import ingest_state_doi_csv
from openfavr.openratebook.store import OpenRatebookStore

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_prod_compose_and_env_prod_example_hardening() -> None:
    """Option 3A: .env.prod.example and docker-compose.prod.yml enforce TLS, healthcheck & secrets."""
    prod_env = (REPO_ROOT / ".env.prod.example").read_text(encoding="utf-8")
    assert "OPENFAVR_PRODUCTION=1" in prod_env
    assert "OPENFAVR_SMTP_USE_TLS=true" in prod_env
    assert "OPENFAVR_SNAPSHOT_DIR=/app/data/snapshots/2026-q4-r2" in prod_env
    assert "OPENFAVR_EXPORT_DIR=/data/state/exports" in prod_env

    prod_cfg = yaml.safe_load((REPO_ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8"))
    web_svc = prod_cfg["services"]["openfavr"]
    worker_svc = prod_cfg["services"]["openfavr-worker"]
    assert "healthcheck" in web_svc
    assert "OPENFAVR_SMTP_USE_TLS" in web_svc["environment"]
    assert "OPENFAVR_SMTP_USE_TLS" in worker_svc["environment"]


def test_multistate_county_to_zip_doi_expansion(tmp_path: Path) -> None:
    """Option 3B: County names & FIPS (TX Harris, FL Miami-Dade, NY Kings, IL Cook) expand to real Census ZCTAs."""
    db_path = tmp_path / "county_zip_ratebook.sqlite"

    fl_csv = tmp_path / "fl_choices.csv"
    fl_csv.write_text(
        "carrier,county,annual_premium,effective_date\nFlorida Carrier,Miami-Dade,3400.00,2026-01-01\n",
        encoding="utf-8",
    )
    res_fl = ingest_state_doi_csv("FL", fl_csv, db_path)
    assert res_fl["unique_zips"] > 30

    tx_csv = tmp_path / "tx_helpinsure.csv"
    tx_csv.write_text(
        "carrier,county_fips,annual_premium,effective_date\nTexas Carrier,48201,2900.00,2026-01-01\n",
        encoding="utf-8",
    )
    res_tx = ingest_state_doi_csv("TX", tx_csv, db_path)
    assert res_tx["unique_zips"] > 30

    ny_csv = tmp_path / "ny_dfs.csv"
    ny_csv.write_text(
        "carrier,borough,annual_premium,effective_date\nEmpire Mutual,Brooklyn,4100.00,2026-01-01\n",
        encoding="utf-8",
    )
    res_ny = ingest_state_doi_csv("NY", ny_csv, db_path)
    assert res_ny["unique_zips"] > 20

    il_csv = tmp_path / "il_doi.csv"
    il_csv.write_text(
        "carrier,county,annual_premium,effective_date\nPrairie Auto,Cook,2600.00,2026-01-01\n",
        encoding="utf-8",
    )
    res_il = ingest_state_doi_csv("IL", il_csv, db_path)
    assert res_il["unique_zips"] > 30

    store = OpenRatebookStore(db_path)
    q_miami = store.lookup_zip("FL", "33131", "compact_suv")
    q_houston = store.lookup_zip("TX", "77002", "compact_suv")
    q_bk = store.lookup_zip("NY", "11201", "compact_suv")
    q_chi = store.lookup_zip("IL", "60607", "compact_suv")
    for q in (q_miami, q_houston, q_bk, q_chi):
        assert q is not None
        assert q.granularity == "doi_survey_zip"
        assert q.uncertainty_pct == Decimal("0.08")


def test_multistate_acquisition_scaffold_build_and_status(tmp_path: Path) -> None:
    """Option 3B: Acquisition playbooks, multi-state compiler isolation, and coverage status summary."""
    assert set(STATE_ACQUISITION_PLAYBOOKS.keys()) == {"TX", "FL", "NY", "IL", "NJ", "PA", "GA", "OH", "NC", "WA"}

    raw_root = tmp_path / "raw_filings"
    scaf = scaffold_state_acquisition_dir("TX", raw_root / "TX")
    assert set(scaf["files_created"]) == {"README.md", "SOURCES.md", "FOIA_REQUEST.md"}
    assert "filingaccess.serff.com/sfa/home/TX" in (raw_root / "TX" / "README.md").read_text(encoding="utf-8")

    # Populate TX with a valid SERFF fixture PDF (skip SOURCES.md hash check) and NY with corrupt PDF
    (raw_root / "TX" / "SOURCES.md").unlink()
    render_carrier_serff_fixture_pdf(
        "progressive",
        "TX",
        {
            "filing_id": "PRGS-TX-2026",
            "carrier": "Progressive Texas",
            "serff_tracking_number": "PRGS-TX-9001",
            "effective_date": "2026-02-01",
            "base_rates": {"bi": "450", "pd": "420", "coll": "600", "comp": "280", "um": "180"},
            "zip_factors": {"75201": {"bi": "1.05", "pd": "1.02", "coll": "1.04", "comp": "1.00", "um": "1.00"}},
        },
        raw_root / "TX" / "prgs_tx.pdf",
    )
    (raw_root / "NY").mkdir(parents=True)
    (raw_root / "NY" / "corrupt.pdf").write_bytes(b"NOT_A_PDF")

    db_path = tmp_path / "multi.sqlite"
    res = build_multistate_ratebook(raw_root, db_path)
    assert res["compiled_states"] == ["TX"]
    assert "NY" in res["errors_by_state"]

    status = summarize_ratebook_status(db_path)
    assert status["total_states"] == 1
    assert "TX" in status["states"]
    assert status["states"]["TX"]["unique_zips"] == 1
    assert status["states"]["TX"]["latest_effective_date"] == "2026-02-01"


def test_ra2_signoff_report_and_new_cli_commands(tmp_path: Path) -> None:
    """Option 2: RA-2 payroll reconciliation report generator and new CLI entry points."""
    out_dir = tmp_path / "ra2_pack"
    rep = generate_ra2_signoff_report(out_dir)
    assert Path(rep["markdown_report"]).exists()
    assert Path(rep["json_report"]).exists()
    assert Path(rep["w2_csv"]).exists()
    assert rep["penny_drift"] == "0.00"
    assert rep["preview_close_seal_match"] is True

    data = json.loads(Path(rep["json_report"]).read_text(encoding="utf-8"))
    assert data["months_closed"] == 12
    by_emp = {r["employee_id"]: r for r in data["employees"]}
    assert Decimal(by_emp["W1"]["w2_box_12_code_l_nontaxable"]) == Decimal("0.00")
    assert Decimal(by_emp["W3"]["taxable_noncompliant_excess"]) > Decimal("0.00")
    assert Decimal(by_emp["W4"]["w2_box_12_code_l_nontaxable"]) == Decimal("4900.50")

    runner = CliRunner()
    r1 = runner.invoke(cli_main, ["ratebook", "init-state", "--state", "FL", "--out-dir", str(tmp_path / "fl_scaf")])
    assert r1.exit_code == 0, r1.output
    assert "FL" in r1.output

    r2 = runner.invoke(cli_main, ["deploy", "acceptance-report", "--out", str(tmp_path / "ra2_cli")])
    assert r2.exit_code == 0, r2.output
    assert '"penny_drift": "0.00"' in r2.output

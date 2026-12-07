"""Rung 1 Tests: 50-State DMV + BLS CPI, CA SERFF Business/20k Uplift, and Outside Judge 8 (Live-Ops Replay)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from openfavr.data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotStore
from openfavr.live_ops_judge import run_live_ops_replay_judge
from openfavr.openratebook.ca_serff_parsers import build_real_ca_openratebook_db


ALL_51_JURISDICTIONS = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI", "ID",
    "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO",
    "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA",
    "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY",
}

RAW_CA_DIR = Path(__file__).resolve().parents[1] / "data" / "raw_filings" / "CA"


def test_fifty_state_dmv_and_bls_cpi() -> None:
    store_base = SnapshotStore(DEFAULT_SNAPSHOT_DIR, apply_bls_insurance_cpi=False)
    store_cpi = SnapshotStore(DEFAULT_SNAPSHOT_DIR, apply_bls_insurance_cpi=True)

    explicit = set(store_base.state_dmv_tax["states"].keys()) - {"DEFAULT"}
    assert explicit == ALL_51_JURISDICTIONS

    # Verify non-16 states (e.g. NV, MT, SC) use their explicit statutory citation, not DEFAULT
    _, _, cit_nv = store_base.get_dmv_and_tax("NV", Decimal("31500"), 4)
    assert "NRS § 371.040" in cit_nv

    p_base, g_base, _ = store_base.get_insurance_estimate("Dallas", "TX", "compact_suv")
    p_cpi, g_cpi, _ = store_cpi.get_insurance_estimate("Dallas", "TX", "compact_suv")
    assert g_base == "state_doi_territory_adjusted"
    assert g_cpi == "state_doi_territory_adjusted_bls_cpi_2026"
    assert p_cpi > p_base


@pytest.mark.skipif(not RAW_CA_DIR.exists(), reason="Real CA SERFF filings directory not present")
def test_ca_serff_favr_business_20k_uplift(tmp_path: Path) -> None:
    res_10k = build_real_ca_openratebook_db(
        RAW_CA_DIR, tmp_path / "ca_10k.sqlite", profile_mode="cdi_2522a_commute_10k"
    )
    res_20k = build_real_ca_openratebook_db(
        RAW_CA_DIR, tmp_path / "ca_20k.sqlite", profile_mode="favr_business_20k"
    )
    uplifts = res_20k["favr_profile_uplift_factors"]
    assert set(uplifts.keys()) == {"IACA-134127792", "CALC-134469132", "PRGS-133915706"}
    assert Decimal(res_20k["sample_compact_suv_premiums"]["94107"]) > Decimal(res_10k["sample_compact_suv_premiums"]["94107"])
    assert Decimal(res_20k["sample_compact_suv_premiums"]["90012"]) > Decimal(res_10k["sample_compact_suv_premiums"]["90012"])


def test_judge_8_live_ops_12month_replay(tmp_path: Path) -> None:
    res = run_live_ops_replay_judge(work_dir=tmp_path)
    print(f"\n[Judge 8 Live-Ops 12-Month Replay] {res}")
    assert res["monthly_line_items"] == 600
    assert res["immutability_enforced"] is True
    assert res["lifecycle_events_ok"] is True
    assert res["w2_tieout_drift"] == "0.00"
    assert res["gl_balanced"] is True
    assert res["pdfs_verified"] == 52
    assert res["all_passed"] is True

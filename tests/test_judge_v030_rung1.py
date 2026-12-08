"""OpenFAVR v0.3.0 (Rung 1 — Zero-Touch Data Plane) Outside Judges 20, 21, and 23."""

from __future__ import annotations

import json
import os
from datetime import date
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient
from hypothesis import given, settings, strategies as st

from openfavr.auth import AuthStore
from openfavr.hris_webhooks import sign_hris_webhook
from openfavr.ledger import FavrLedger
from openfavr.models import FavrProgramConfig
from openfavr.multiyear_judge import (
    DriverTrajectory,
    MultiYearScenario,
    evaluate_multiyear_trajectory,
    oracle_multiyear_trajectory,
    run_judge_23_multiyear_fuzzer,
)
from openfavr.v030_judges import (
    _resolve_golden_vin_fixture,
    run_judge_20_dual_engine_postgres_parity,
    run_judge_21_vin_and_hris_idempotency,
)
from openfavr.vin_decoder import NhtsaVpicClient
from openfavr.web import app


def test_judge_20_alembic_and_dual_engine_postgres_parity() -> None:
    """Outside Judge 20: Alembic migration cycle + SQLite WAL vs PostgreSQL 50-driver 12-month parity."""
    res = run_judge_20_dual_engine_postgres_parity()
    assert res["alembic_sqlite_roundtrip"] is True
    assert res["sqlite_audit_chain_valid"] is True
    assert res["all_passed"] is True
    if os.environ.get("CI", "").strip().lower() in {"1", "true", "yes"} or os.environ.get(
        "OPENFAVR_TEST_POSTGRES_URL", ""
    ).strip():
        assert res["postgres_tested"] is True
        assert res["alembic_postgres_roundtrip"] is True
        assert res["postgres_audit_chain_valid"] is True
        assert res["mismatched_line_items"] == 0
        assert res["w2_drift_cents"] == 0
        assert res["seals_matched"] == 12


def test_judge_21_nhtsa_vpic_25_vins_and_hris_idempotency() -> None:
    """Outside Judge 21: >=25 NHTSA vPIC VIN cross-checks + out-of-order/duplicate HRIS idempotency."""
    res = run_judge_21_vin_and_hris_idempotency()
    assert res["vins_verified"] >= 25
    assert res["cache_hits"] >= 25
    assert res["ev_vins_detected"] >= 4
    assert res["spoofs_caught"] == 4
    assert res["conflict_payload_rejected"] is True
    assert res["hris_seals_identical"] == 3
    assert res["hris_payroll_drift_cents"] == 0
    assert res["all_passed"] is True


@st.composite
def _multiyear_scenario_strategy(draw: st.DrawFn) -> MultiYearScenario:
    ret = draw(st.sampled_from((3, 4)))
    std_by_yr = {
        2025: draw(st.sampled_from((31000_00, 32000_00, 34000_00))),
        2026: draw(st.sampled_from((34000_00, 35000_00, 36000_00))),
        2027: draw(st.sampled_from((36000_00, 38000_00, 40000_00))),
    }
    n_drivers = draw(st.integers(min_value=4, max_value=7))
    drivers: list[DriverTrajectory] = []
    for i in range(n_drivers):
        hire_m = draw(st.integers(min_value=0, max_value=14))
        hire_d = draw(st.integers(min_value=1, max_value=28))
        has_term = draw(st.booleans())
        term_m = draw(st.integers(min_value=hire_m, max_value=35)) if has_term else None
        term_d = (
            draw(st.integers(min_value=hire_d if term_m == hire_m else 1, max_value=28))
            if term_m is not None
            else 28
        )
        has_swap = draw(st.booleans()) and (term_m is None or term_m > hire_m + 1)
        swap_m = (
            draw(st.integers(min_value=hire_m + 1, max_value=term_m if term_m is not None else 35))
            if has_swap
            else None
        )
        base_miles = draw(st.integers(min_value=200, max_value=1400))
        miles = tuple(
            draw(st.integers(min_value=max(0, base_miles - 150), max_value=base_miles + 150))
            for _ in range(36)
        )
        drivers.append(
            DriverTrajectory(
                driver_id=f"HD{i+1}",
                hire_month=hire_m,
                hire_day=hire_d,
                termination_month=term_m,
                term_day=term_d,
                is_management=draw(st.booleans()),
                initial_model_year=draw(st.integers(min_value=2020, max_value=2025)),
                initial_cost_as_new_cents=draw(st.sampled_from((27000_00, 29500_00, 32000_00, 35500_00))),
                first_allowance_year=2025 + (hire_m // 12),
                swap_month=swap_m,
                swap_model_year=draw(st.integers(min_value=2024, max_value=2027)),
                swap_cost_as_new_cents=draw(st.sampled_from((28000_00, 33000_00, 39000_00))),
                monthly_fixed_cents=draw(st.integers(min_value=300_00, max_value=700_00)),
                monthly_variable_cents=draw(st.integers(min_value=100_00, max_value=350_00)),
                monthly_dep_cents=draw(st.integers(min_value=150_00, max_value=450_00)),
                monthly_miles=miles,
            )
        )
    return MultiYearScenario(retention_years=ret, std_cost_cents_by_year=std_by_yr, drivers=tuple(drivers))


@given(scenario=_multiyear_scenario_strategy())
@settings(max_examples=500, deadline=None)
def test_hypothesis_multiyear_statutory_property(scenario: MultiYearScenario) -> None:
    """Hypothesis property check: evaluator strictly matches clean-room oracle across 36-month histories."""
    got = evaluate_multiyear_trajectory(scenario)
    exp = oracle_multiyear_trajectory(scenario)
    assert got == exp
    for yr in (2025, 2026, 2027):
        assert int(got[yr]["tax_free_cents"]) + int(got[yr]["taxable_cents"]) == int(
            got[yr]["total_paid_cents"]
        )


def test_judge_23_100k_multiyear_fuzzer() -> None:
    """Outside Judge 23: 100,000 randomized 36-month trajectories vs clean-room Rev. Proc. 2019-46 oracle."""
    res = run_judge_23_multiyear_fuzzer(trials=100_000)
    assert res["trials"] == 100_000
    assert res["mismatches"] == 0
    assert res["false_tax_free_count"] == 0
    assert res["swaps_tested"] > 10_000
    assert res["pre_dec_terminations_tested"] > 10_000
    assert res["one_day_gaps_tested"] > 1_000
    assert res["basis_rollovers_tested"] > 1_000
    assert res["all_passed"] is True


def test_web_vin_and_hris_webhook_endpoints(tmp_path: Path, monkeypatch) -> None:
    """Verify GET /api/vin/{vin} and POST /api/webhooks/hris/{provider} with HMAC enforcement."""
    db_path = tmp_path / "web_v030.sqlite"
    ledger = FavrLedger(db_path)
    AuthStore(db_path)
    ledger.upsert_program(
        "MAIN",
        FavrProgramConfig(
            program_name="Web V030 Plan",
            tax_year=2026,
            standard_vehicle_id="toyota_rav4_le_2026",
            retention_years=4,
        ),
    )

    vin_client = NhtsaVpicClient(db_path)
    vin_client.seed_cache_from_fixture(_resolve_golden_vin_fixture())

    monkeypatch.setenv("OPENFAVR_PORTAL_DB", str(db_path))
    monkeypatch.setenv("OPENFAVR_HRIS_WEBHOOK_SECRET", "v030-webhook-hmac-secret")

    client = TestClient(app)
    r_vin = client.get("/api/vin/5YJ3E1EA9PF000001")
    assert r_vin.status_code == 200
    body_vin = r_vin.json()
    assert body_vin["make"].upper() == "TESLA"
    assert body_vin["fuel_type"] == "ev"
    assert body_vin["cached"] is True

    hook_payload = json.dumps(
        {
            "delivery_id": "wh-web-001",
            "event_type": "hire",
            "employee_id": "EMP-WH-1",
            "effective_date": "2026-01-01",
            "payload": {
                "name": "Webhook Driver",
                "residence": {"city": "Austin", "state": "TX", "zip_code": "78701"},
            },
        }
    ).encode("utf-8")

    # Missing/bad signature must be rejected 401
    r_bad = client.post(
        "/api/webhooks/hris/gusto",
        content=hook_payload,
        headers={"Content-Type": "application/json", "X-OpenFAVR-Signature": "sha256=deadbeef"},
    )
    assert r_bad.status_code == 401

    sig = sign_hris_webhook(hook_payload, "v030-webhook-hmac-secret")
    r_ok = client.post(
        "/api/webhooks/hris/gusto",
        content=hook_payload,
        headers={"Content-Type": "application/json", "X-OpenFAVR-Signature": sig},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["status"] == "processed"

    # Re-delivery with same delivery_id + payload is idempotent
    r_dup = client.post(
        "/api/webhooks/hris/gusto",
        content=hook_payload,
        headers={"Content-Type": "application/json", "X-OpenFAVR-Signature": sig},
    )
    assert r_dup.status_code == 200
    assert r_dup.json()["idempotent"] is True

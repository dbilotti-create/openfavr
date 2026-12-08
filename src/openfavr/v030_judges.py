"""OpenFAVR v0.3.0 Outside Judges 20 & 21: Dual-Engine PostgreSQL Parity, NHTSA vPIC VIN & HRIS Idempotency."""

from __future__ import annotations

import json
import os
import random
import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from .auth import AuthStore
from .data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotStore
from .db import open_db_connection, run_alembic_migrations
from .hris_webhooks import HrisWebhookEvent, ingest_hris_webhook
from .ledger import FavrLedger
from .live_ops_judge import replay_50_drivers_on_ledger
from .models import FavrProgramConfig, MileageTrip, VehicleDeclaration, q_cent
from .vin_decoder import NhtsaVpicClient, cross_check_declaration_against_vpic


def _resolve_golden_vin_fixture() -> Path:
    candidates = [
        Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "nhtsa_vpic_golden_25.json",
        Path.cwd() / "tests" / "fixtures" / "nhtsa_vpic_golden_25.json",
    ]
    for c in candidates:
        if c.exists():
            return c
    raise FileNotFoundError("tests/fixtures/nhtsa_vpic_golden_25.json not found")


def _reset_postgres_schema(pg_url: str) -> None:
    """Drop all known tables cleanly on an ephemeral CI test Postgres database before Alembic roundtrip."""
    tables = (
        "alembic_version",
        "hris_webhook_deliveries",
        "vin_decode_cache",
        "close_policies",
        "period_line_items",
        "period_adjustments",
        "export_artifacts",
        "declaration_reviews",
        "encrypted_documents",
        "period_closes",
        "shortfall_claims",
        "mileage_trips",
        "declarations",
        "employee_events",
        "employees",
        "programs",
        "processed_imap_uids",
        "audit_events",
        "driver_action_tokens",
        "sessions",
        "magic_links",
        "users",
    )
    with open_db_connection(pg_url, immediate=True) as conn:
        for t in tables:
            conn.execute(f"DROP TABLE IF EXISTS {t} CASCADE")


def run_judge_20_dual_engine_postgres_parity(
    postgres_url: str | None = None,
) -> dict[str, Any]:
    """Outside Judge 20: Alembic roundtrip + 50-driver 12-month SQLite WAL vs PostgreSQL parity."""
    pg_url = (postgres_url or os.environ.get("OPENFAVR_TEST_POSTGRES_URL", "")).strip()
    is_ci = os.environ.get("CI", "").strip().lower() in {"1", "true", "yes"}
    if not pg_url and is_ci:
        raise RuntimeError(
            "CI=true requires OPENFAVR_TEST_POSTGRES_URL to execute Outside Judge 20 against live PostgreSQL 16."
        )

    with tempfile.TemporaryDirectory(prefix="openfavr_judge20_") as tmp:
        root = Path(tmp)
        sqlite_db = root / "parity_sqlite.db"

        # 1. Verify full Alembic upgrade -> downgrade -> upgrade cycle on SQLite
        run_alembic_migrations(sqlite_db, "head")
        run_alembic_migrations(sqlite_db, "base")
        run_alembic_migrations(sqlite_db, "head")

        # 2. Run 50-driver 12-month replay on SQLite WAL
        sqlite_ledger = FavrLedger(sqlite_db)
        sqlite_auth = AuthStore(sqlite_db)
        sqlite_res = replay_50_drivers_on_ledger(sqlite_ledger, root=root / "sq_out", generate_artifacts=False)
        sqlite_auth.append_audit_event("judge20", "admin", "parity_replay", "MAIN", {"engine": "sqlite"})
        sqlite_chain_ok = bool(sqlite_auth.verify_audit_chain()[0])

        sqlite_seals = {
            f"2026-{m:02d}": sqlite_ledger.get_period_line_items(f"2026-{m:02d}")
            for m in range(1, 13)
        }
        sqlite_w2 = {w["employee_id"]: w for w in sqlite_ledger.annual_w2_summary(2026)}

        if not pg_url:
            return {
                "postgres_tested": False,
                "alembic_sqlite_roundtrip": True,
                "sqlite_all_passed": bool(sqlite_res["all_passed"]),
                "sqlite_audit_chain_valid": sqlite_chain_ok,
                "seals_matched": 0,
                "w2_drift_cents": None,
                "all_passed": bool(sqlite_res["all_passed"] and sqlite_chain_ok),
            }

        # 3. Verify Alembic roundtrip + 50-driver 12-month replay on live PostgreSQL
        _reset_postgres_schema(pg_url)
        run_alembic_migrations(pg_url, "head")
        run_alembic_migrations(pg_url, "base")
        run_alembic_migrations(pg_url, "head")

        pg_ledger = FavrLedger(pg_url)
        pg_auth = AuthStore(pg_url)
        pg_res = replay_50_drivers_on_ledger(pg_ledger, root=root / "pg_out", generate_artifacts=False)
        pg_auth.append_audit_event("judge20", "admin", "parity_replay", "MAIN", {"engine": "postgres"})
        pg_chain_ok = bool(pg_auth.verify_audit_chain()[0])

        # 4. Compare every line item across all 12 months and all 50 annual W-2 summaries
        mismatched_items = 0
        for m in range(1, 13):
            ym = f"2026-{m:02d}"
            sq_rows = sqlite_seals[ym]
            pg_rows = pg_ledger.get_period_line_items(ym)
            if len(sq_rows) != len(pg_rows):
                mismatched_items += abs(len(sq_rows) - len(pg_rows)) + 1
                continue
            for sr, pr in zip(sq_rows, pg_rows):
                for key in (
                    "employee_id",
                    "state",
                    "active_days",
                    "tax_free_reimbursement",
                    "taxable_high_mileage_wages",
                    "taxable_noncompliant_excess",
                    "ca_2802_true_up",
                    "employer_fica_tax",
                    "compliant",
                ):
                    if str(sr[key]) != str(pr[key]):
                        mismatched_items += 1

        pg_w2 = {w["employee_id"]: w for w in pg_ledger.annual_w2_summary(2026)}
        drift_dollars = Decimal("0.00")
        for eid, sw in sqlite_w2.items():
            pw = pg_w2.get(eid)
            if pw is None:
                drift_dollars += Decimal("999999.00")
                continue
            for col in (
                "annual_total_paid",
                "w2_box_1_3_5_taxable",
                "w2_box_12_code_l_nontaxable",
                "annual_nontaxable_reimbursement",
                "annual_employer_fica",
            ):
                drift_dollars += abs(Decimal(str(sw[col])) - Decimal(str(pw[col])))

        w2_drift_cents = int((drift_dollars * 100).to_integral_value())

        # Compare period_closes seal_sha256 across all 12 months
        seals_matched = 0
        with open_db_connection(sqlite_db) as sconn, open_db_connection(pg_url) as pconn:
            s_closes = {
                r["period_ym"]: r["seal_sha256"]
                for r in sconn.execute("SELECT period_ym, seal_sha256 FROM period_closes").fetchall()
            }
            p_closes = {
                r["period_ym"]: r["seal_sha256"]
                for r in pconn.execute("SELECT period_ym, seal_sha256 FROM period_closes").fetchall()
            }
            for ym, sh in s_closes.items():
                if p_closes.get(ym) == sh:
                    seals_matched += 1

        all_passed = (
            bool(sqlite_res["all_passed"])
            and bool(pg_res["all_passed"])
            and sqlite_chain_ok
            and pg_chain_ok
            and mismatched_items == 0
            and w2_drift_cents == 0
            and seals_matched == 12
        )
        return {
            "postgres_tested": True,
            "alembic_sqlite_roundtrip": True,
            "alembic_postgres_roundtrip": True,
            "sqlite_audit_chain_valid": sqlite_chain_ok,
            "postgres_audit_chain_valid": pg_chain_ok,
            "mismatched_line_items": mismatched_items,
            "seals_matched": seals_matched,
            "w2_drift_cents": w2_drift_cents,
            "all_passed": all_passed,
        }


def run_judge_21_vin_and_hris_idempotency() -> dict[str, Any]:
    """Outside Judge 21: >=25 real NHTSA vPIC VIN cross-checks + out-of-order/duplicate HRIS idempotency."""
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    fixture_path = _resolve_golden_vin_fixture()
    payload = json.loads(fixture_path.read_text(encoding="utf-8"))
    results = payload["Results"]
    std_msrp = store.get_vehicle("toyota_rav4_le_2026").msrp

    with tempfile.TemporaryDirectory(prefix="openfavr_judge21_") as tmp:
        root = Path(tmp)
        db_vin = root / "vin.db"
        client = NhtsaVpicClient(db_vin)
        seeded = client.seed_cache_from_fixture(fixture_path)

        vins_verified = 0
        epa_matches = 0
        ev_detected = 0
        cache_hits = 0

        for raw in results:
            vin = raw["VIN"]
            decoded = client.decode_vin(vin, store=store)
            if decoded.cached:
                cache_hits += 1
            if decoded.fuel_type == "ev":
                ev_detected += 1
            if decoded.matched_epa_vehicle_id:
                epa_matches += 1
            chk = cross_check_declaration_against_vpic(
                decoded,
                declared_make=raw["Make"],
                declared_model=raw["Model"],
                declared_year=int(raw["ModelYear"]),
                declared_fuel_type=decoded.fuel_type or "gasoline",
            )
            if chk["verified"]:
                vins_verified += 1

        # Test spoof / mismatch rejections (year, make/model, EV-vs-ICE fuel, sub-90% §6.05(5) basis)
        spoofs_caught = 0
        rav4 = client.decode_vin("2T3P1RFVXPW000001", store=store)
        model3 = client.decode_vin("5YJ3E1EA9PF000001", store=store)
        corolla = client.decode_vin("5YFB4MDE8PP000001", store=store)

        if not cross_check_declaration_against_vpic(
            rav4, declared_make="Toyota", declared_model="RAV4", declared_year=2025
        )["verified"]:
            spoofs_caught += 1
        if not cross_check_declaration_against_vpic(
            rav4, declared_make="Honda", declared_model="CR-V", declared_year=2023
        )["verified"]:
            spoofs_caught += 1
        if not cross_check_declaration_against_vpic(
            model3, declared_make="Tesla", declared_model="Model 3", declared_year=2023, declared_fuel_type="gasoline"
        )["verified"]:
            spoofs_caught += 1
        cost_chk = cross_check_declaration_against_vpic(
            corolla,
            declared_make="Toyota",
            declared_model="Corolla",
            declared_year=2023,
            standard_auto_cost=std_msrp,
        )
        if not cost_chk["verified"] and any("VIN_COST_BELOW_90_PCT" in iss for iss in cost_chk["issues"]):
            spoofs_caught += 1

        # HRIS webhook replay: in-order Ledger A vs duplicated + shuffled out-of-order Ledger B
        prog = FavrProgramConfig(
            program_name="HRIS Idempotency Test Fleet",
            tax_year=2026,
            standard_vehicle_id="toyota_rav4_le_2026",
            retention_years=4,
        )
        canonical_events: list[HrisWebhookEvent] = []
        cities = [
            ("Dallas", "TX", "75201"),
            ("Austin", "TX", "78701"),
            ("Denver", "CO", "80202"),
            ("Seattle", "WA", "98101"),
            ("Atlanta", "GA", "30303"),
            ("Columbus", "OH", "43215"),
        ]
        for idx in range(1, 7):
            eid = f"H{idx:03d}"
            city, st, zc = cities[idx - 1]
            canonical_events.append(
                HrisWebhookEvent(
                    delivery_id=f"deliv-hire-{eid}",
                    provider="gusto",
                    event_type="hire",
                    employee_id=eid,
                    effective_date=date(2026, 1, 1),
                    payload={
                        "name": f"HRIS Driver {idx}",
                        "residence": {"city": city, "state": st, "zip_code": zc},
                        "is_management": False,
                    },
                )
            )
        # H002 moves to San Francisco CA on 2026-02-01
        canonical_events.append(
            HrisWebhookEvent(
                delivery_id="deliv-move-H002",
                provider="gusto",
                event_type="address_changed",
                employee_id="H002",
                effective_date=date(2026, 2, 1),
                payload={"residence": {"city": "San Francisco", "state": "CA", "zip_code": "94107"}},
            )
        )
        # H006 terminates 2026-02-15 and is rehired 2026-03-01
        canonical_events.append(
            HrisWebhookEvent(
                delivery_id="deliv-term-H006",
                provider="gusto",
                event_type="termination",
                employee_id="H006",
                effective_date=date(2026, 2, 15),
                payload={"termination_date": "2026-02-15"},
            )
        )
        canonical_events.append(
            HrisWebhookEvent(
                delivery_id="deliv-rehire-H006",
                provider="gusto",
                event_type="rehire",
                employee_id="H006",
                effective_date=date(2026, 3, 1),
                payload={"hire_date": "2026-03-01"},
            )
        )

        # Ledger A: strictly in-order once
        db_a = root / "hris_a.db"
        ledger_a = FavrLedger(db_a)
        auth_a = AuthStore(db_a)
        ledger_a.upsert_program("MAIN", prog)

        # Ledger B: duplicated 3x and shuffled completely out of order!
        db_b = root / "hris_b.db"
        ledger_b = FavrLedger(db_b)
        auth_b = AuthStore(db_b)
        ledger_b.upsert_program("MAIN", prog)

        for ev in canonical_events:
            ingest_hris_webhook(ledger_a, auth_a, ev)

        rng = random.Random(20260301)
        shuffled = canonical_events * 3
        rng.shuffle(shuffled)
        duplicate_hits = 0
        for ev in shuffled:
            res = ingest_hris_webhook(ledger_b, auth_b, ev)
            if res.get("idempotent"):
                duplicate_hits += 1

        # Verify payload-conflict collision raises ValueError and preserves existing state
        conflict_rejected = False
        try:
            ingest_hris_webhook(
                ledger_b,
                auth_b,
                HrisWebhookEvent(
                    delivery_id="deliv-move-H002",
                    provider="gusto",
                    event_type="address_changed",
                    employee_id="H002",
                    effective_date=date(2026, 2, 1),
                    payload={"residence": {"city": "Miami", "state": "FL", "zip_code": "33101"}},
                ),
            )
        except ValueError:
            conflict_rejected = True

        # Add identical §6.06 declarations and 3 months of trips to A and B, then close 2026-01..2026-03
        trips: list[MileageTrip] = []
        for idx in range(1, 7):
            eid = f"H{idx:03d}"
            decl = VehicleDeclaration(
                employee_id=eid,
                declaration_type="initial",
                submitted_date=date(2026, 1, 5),
                coverage_start_date=date(2026, 1, 1),
                make="Toyota",
                model="RAV4",
                model_year=2025,
                purchase_or_cap_cost=std_msrp,
                cost_as_new=std_msrp,
                first_allowance_year=2026,
                first_year_standard_auto_cost=std_msrp,
                insurance_limits_verified=True,
                policy_expiration_date=date(2026, 12, 31),
                odometer_reading=12000,
                no_prohibited_depreciation_attested=True,
            )
            ledger_a.record_declaration(f"DECL-{eid}", decl)
            ledger_b.record_declaration(f"DECL-{eid}", decl)
            for m in (1, 2, 3):
                trips.append(
                    MileageTrip(
                        trip_id=f"TR-{eid}-M{m:02d}",
                        employee_id=eid,
                        trip_date=date(2026, m, 10),
                        submitted_date=date(2026, m, 12),
                        origin="Office",
                        destination="Client",
                        business_purpose="Sales call",
                        miles=Decimal("900.00"),
                    )
                )
        ledger_a.record_trips(trips)
        ledger_b.record_trips(trips)

        seals_identical = 0
        hris_drift = Decimal("0.00")
        for m in (1, 2, 3):
            ym = f"2026-{m:02d}"
            ca = ledger_a.close_month("MAIN", ym, store)
            cb = ledger_b.close_month("MAIN", ym, store)
            if ca["seal_sha256"] == cb["seal_sha256"]:
                seals_identical += 1
            hris_drift += abs(Decimal(ca["total_tax_free"]) - Decimal(cb["total_tax_free"]))
            hris_drift += abs(Decimal(ca["total_taxable_wages"]) - Decimal(cb["total_taxable_wages"]))

        drift_cents = int((hris_drift * 100).to_integral_value())

        all_passed = (
            seeded >= 25
            and vins_verified == 25
            and cache_hits == 25
            and ev_detected == 4
            and epa_matches >= 20
            and spoofs_caught == 4
            and duplicate_hits == len(canonical_events) * 2
            and conflict_rejected
            and seals_identical == 3
            and drift_cents == 0
        )

        return {
            "vins_seeded": seeded,
            "vins_verified": vins_verified,
            "cache_hits": cache_hits,
            "ev_vins_detected": ev_detected,
            "epa_catalog_matches": epa_matches,
            "spoofs_caught": spoofs_caught,
            "duplicate_webhooks_ignored": duplicate_hits,
            "conflict_payload_rejected": conflict_rejected,
            "hris_seals_identical": seals_identical,
            "hris_payroll_drift_cents": drift_cents,
            "all_passed": all_passed,
        }

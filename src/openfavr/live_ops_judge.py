"""Outside Judge 8: 50-Driver, 12-State, 12-Month Live-Ops Payroll Replay Judge."""

from __future__ import annotations

import calendar
import copy
import hashlib
import tempfile
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pymupdf

from .data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotStore
from .exporters import (
    export_adp_csv,
    export_gl_journal_csv,
    export_gusto_csv,
    export_rippling_csv,
    export_w2_box12l_csv,
)
from .ledger import FavrLedger, PeriodAlreadyClosedError
from .models import (
    Employee,
    FavrProgramConfig,
    Locality,
    MileageTrip,
    VehicleDeclaration,
    q_cent,
)
from .pdf_renderer import (
    render_cpa_signoff_binder_pdf,
    render_plan_document_pdf,
    render_section_607_pdf,
)


STATES_12 = [
    ("San Francisco", "CA"),
    ("Los Angeles", "CA"),
    ("Dallas", "TX"),
    ("New York", "NY"),
    ("Miami", "FL"),
    ("Chicago", "IL"),
    ("Seattle", "WA"),
    ("Denver", "CO"),
    ("Phoenix", "AZ"),
    ("Atlanta", "GA"),
    ("Des Moines", "IA"),
    ("Boston", "MA"),
    ("Columbus", "OH"),
]


def _make_q3_fuel_spike_store(base_store: SnapshotStore) -> SnapshotStore:
    """Create a Q3 snapshot instance reflecting a +25% gasoline & diesel price spike."""
    q3 = copy.deepcopy(base_store)
    q3.snapshot_id = "2026-q3-fuel-spike"
    q3.eia_fuel["national_regular"] = str(round(Decimal(q3.eia_fuel["national_regular"]) * Decimal("1.25"), 3))
    for k, v in list(q3.eia_fuel["padd_regular"].items()):
        q3.eia_fuel["padd_regular"][k] = str(round(Decimal(v) * Decimal("1.25"), 3))
    for k, v in list(q3.eia_fuel["monitored_states_regular"].items()):
        q3.eia_fuel["monitored_states_regular"][k] = str(round(Decimal(v) * Decimal("1.25"), 3))
    q3.manifest_sha256 = hashlib.sha256(b"2026-q3-fuel-spike-1.25x").hexdigest()
    return q3


def run_live_ops_replay_judge(work_dir: Path | str | None = None) -> dict[str, Any]:
    """Simulate 50 drivers across 12 states through 12 sequential monthly payroll closes."""
    if work_dir is None:
        with tempfile.TemporaryDirectory(prefix="openfavr_liveops_") as tmp:
            return _run_live_ops_in_dir(Path(tmp))
    return _run_live_ops_in_dir(Path(work_dir))


def _run_live_ops_in_dir(root: Path) -> dict[str, Any]:
    db_path = root / "live_ops.sqlite"
    ledger = FavrLedger(db_path)
    return replay_50_drivers_on_ledger(ledger, root=root, generate_artifacts=True)


def replay_50_drivers_on_ledger(
    ledger: FavrLedger,
    root: Path | None = None,
    *,
    generate_artifacts: bool = False,
) -> dict[str, Any]:
    """Run the 50-driver, 12-state, 12-month payroll replay against any FavrLedger backend."""
    if root is None and generate_artifacts:
        with tempfile.TemporaryDirectory(prefix="openfavr_liveops_exp_") as tmp:
            return replay_50_drivers_on_ledger(ledger, root=Path(tmp), generate_artifacts=True)

    base_store = SnapshotStore(DEFAULT_SNAPSHOT_DIR, apply_bls_insurance_cpi=True)
    q3_store = _make_q3_fuel_spike_store(base_store)

    prog = FavrProgramConfig(
        program_name="National Field Fleet 2026",
        tax_year=2026,
        standard_vehicle_id="toyota_rav4_le_2026",
        retention_years=4,
        projected_annual_business_miles=15000,
        projected_total_annual_miles=20000,
        optional_high_mileage_rate=Decimal("0.12"),
        high_mileage_threshold=18000,
    )
    ledger.upsert_program("MAIN", prog)
    std_msrp = base_store.get_vehicle(prog.standard_vehicle_id).msrp

    # Build 50 drivers across 12 states
    employees: list[Employee] = []
    for i in range(1, 51):
        eid = f"D{i:03d}"
        city, st = STATES_12[(i - 1) % len(STATES_12)]
        # Make D003 start in Dallas TX and move to SF CA in Month 5
        if eid == "D003":
            city, st = "Dallas", "TX"
        emp = Employee(
            employee_id=eid,
            name=f"Driver {i:03d}",
            residence=Locality(city=city, state=st),
            driving_territory=Locality(city=city, state=st),
            hire_date=date(2025, 1, 1),
            is_management=(i % 5 == 0),  # 10/50 = 20% management (<50%)
            projected_annual_business_miles=15000,
            projected_total_annual_miles=20000,
        )
        employees.append(emp)
        ledger.upsert_employee(emp)

        # Initial/annual declaration with 6-month insurance policy expiring 2026-06-30 for D010 & D011,
        # and 2026-12-31 for everyone else
        exp_date = date(2026, 6, 30) if eid in {"D010", "D011"} else date(2026, 12, 31)
        ledger.record_declaration(
            f"DECL-INIT-{eid}",
            VehicleDeclaration(
                employee_id=eid,
                declaration_type="annual",
                submitted_date=date(2026, 1, 10),
                coverage_start_date=date(2026, 1, 1),
                make="Toyota",
                model="RAV4",
                model_year=2025,
                purchase_or_cap_cost=std_msrp,
                insurance_limits_verified=True,
                policy_expiration_date=exp_date,
                odometer_reading=15000,
                no_prohibited_depreciation_attested=True,
            ),
        )

    # Inject lifecycle events:
    # 1. D003 moves Dallas TX -> San Francisco CA effective 2026-05-01
    ledger.record_event(
        "EV-MOVE-D003",
        "D003",
        date(2026, 5, 1),
        "locality_move",
        {
            "residence": {"city": "San Francisco", "state": "CA", "zip_code": "94107"},
            "driving_territory": {"city": "San Francisco", "state": "CA", "zip_code": "94107"},
        },
    )
    # 2. D004 & D005 swap cars on 2026-08-01; D004 files within 10 days (compliant), D005 files late on 2026-09-10 (disqualified!)
    ledger.record_event("EV-SWAP-D004", "D004", date(2026, 8, 1), "vehicle_swap", {"new_vehicle": "2026 Honda CR-V"})
    ledger.record_declaration(
        "DECL-SWAP-D004",
        VehicleDeclaration(
            employee_id="D004",
            declaration_type="initial",
            submitted_date=date(2026, 8, 11),
            coverage_start_date=date(2026, 8, 1),
            make="Honda",
            model="CR-V",
            model_year=2026,
            purchase_or_cap_cost=std_msrp,
            insurance_limits_verified=True,
            policy_expiration_date=date(2027, 2, 1),
            odometer_reading=500,
            no_prohibited_depreciation_attested=True,
        ),
    )
    ledger.record_event("EV-SWAP-D005", "D005", date(2026, 8, 1), "vehicle_swap", {"new_vehicle": "2026 Subaru Forester"})
    ledger.record_declaration(
        "DECL-SWAP-D005",
        VehicleDeclaration(
            employee_id="D005",
            declaration_type="initial",
            submitted_date=date(2026, 9, 10),  # 40 days late (>30 days)
            coverage_start_date=date(2026, 8, 1),
            make="Subaru",
            model="Forester",
            model_year=2026,
            purchase_or_cap_cost=std_msrp,
            insurance_limits_verified=True,
            policy_expiration_date=date(2027, 2, 1),
            odometer_reading=800,
            no_prohibited_depreciation_attested=True,
        ),
    )

    # 3. D010 renews expired 6-month insurance in August (month 7 was lapsed, month 8 recovers); D011 stays lapsed
    ledger.record_declaration(
        "DECL-RENEW-D010",
        VehicleDeclaration(
            employee_id="D010",
            declaration_type="annual",
            submitted_date=date(2026, 8, 5),
            coverage_start_date=date(2026, 8, 1),
            make="Toyota",
            model="RAV4",
            model_year=2025,
            purchase_or_cap_cost=std_msrp,
            insurance_limits_verified=True,
            policy_expiration_date=date(2027, 2, 1),
            odometer_reading=22000,
            no_prohibited_depreciation_attested=True,
        ),
    )

    # 4. CA §2802 shortfall claim for D001 in Month 9 ($420.00 approved tax-free true-up)
    ledger.record_shortfall_claim(
        claim_id="CLM-CA-D001",
        employee_id="D001",
        period_ym="2026-09",
        state="CA",
        documented_actual_cost=Decimal("1320.00"),
        approved_true_up=Decimal("420.00"),
        receipt_ref="INV-SF-2026-09",
    )

    # Generate 12 months of weekly trips (4 trips/month) for all 50 drivers
    all_trips: list[MileageTrip] = []
    for m in range(1, 13):
        for i in range(1, 51):
            eid = f"D{i:03d}"
            # D020 drives 350 miles/month (4,200/yr -> fails Month 12 annual 12,000 floor)
            # D021 drives 1,600 miles/month (19,200/yr -> earns taxable high-mileage above 18,000)
            if eid == "D020":
                monthly_miles = Decimal("350.00")
            elif eid == "D021":
                monthly_miles = Decimal("1600.00")
            else:
                monthly_miles = Decimal("1250.00")

            per_trip = q_cent(monthly_miles / Decimal("4"))
            sub_lag = 75 if (eid == "D022" and m == 3) else 4
            for w in range(4):
                t_date = date(2026, m, 3 + w * 7)
                all_trips.append(
                    MileageTrip(
                        trip_id=f"TR-{eid}-{m:02d}-W{w+1}",
                        employee_id=eid,
                        trip_date=t_date,
                        submitted_date=t_date + timedelta(days=sub_lag),
                        origin="Base Office",
                        destination=f"Regional Client M{m:02d}-W{w+1}",
                        business_purpose=f"Weekly territory sales & support M{m:02d}-W{w+1}",
                        miles=per_trip,
                    )
                )
    ledger.record_trips(all_trips)

    # Sequentially close Months 1..12 (using Q3 fuel spike snapshot for Months 7..9)
    closes: list[dict[str, Any]] = []
    for m in range(1, 13):
        period_ym = f"2026-{m:02d}"
        snap = q3_store if m in (7, 8, 9) else base_store
        closes.append(ledger.close_month("MAIN", period_ym, snap))

    # Verify immutability: attempting to re-close 2026-03 must raise PeriodAlreadyClosedError
    immutability_enforced = False
    try:
        ledger.close_month("MAIN", "2026-03", base_store)
    except PeriodAlreadyClosedError:
        immutability_enforced = True

    # Aggregate 600 monthly items, 4 quarterly Form 941 summaries, and 50 annual W-2 summaries
    all_items: list[dict[str, Any]] = []
    for m in range(1, 13):
        all_items.extend(ledger.get_period_line_items(f"2026-{m:02d}"))

    q941s = [ledger.quarterly_941_summary(2026, q) for q in range(1, 5)]
    w2_rows = ledger.annual_w2_summary(2026)

    sum_m_tf = q_cent(sum((Decimal(i["tax_free_reimbursement"]) for i in all_items), Decimal("0.00")))
    sum_m_tx = q_cent(sum((Decimal(i["taxable_high_mileage_wages"]) + Decimal(i["taxable_noncompliant_excess"]) for i in all_items), Decimal("0.00")))
    sum_q_tf = q_cent(sum((Decimal(q["total_tax_free_reimbursements"]) for q in q941s), Decimal("0.00")))
    sum_q_tx = q_cent(sum((Decimal(q["total_taxable_wages_941"]) for q in q941s), Decimal("0.00")))
    sum_w2_nontax = q_cent(
        sum((Decimal(w.get("annual_nontaxable_reimbursement", w["w2_box_12_code_l_nontaxable"])) for w in w2_rows), Decimal("0.00"))
    )
    sum_w2_12l = q_cent(sum((Decimal(w["w2_box_12_code_l_nontaxable"]) for w in w2_rows), Decimal("0.00")))
    sum_w2_tx = q_cent(sum((Decimal(w["w2_box_1_3_5_taxable"]) for w in w2_rows), Decimal("0.00")))
    sum_w2_paid = q_cent(sum((Decimal(w["annual_total_paid"]) for w in w2_rows), Decimal("0.00")))

    tieout_drift = abs((sum_m_tf + sum_m_tx) - sum_w2_paid) + abs(sum_m_tf - sum_q_tf) + abs(sum_q_tf - sum_w2_nontax) + abs(sum_m_tx - sum_q_tx) + abs(sum_q_tx - sum_w2_tx)

    # Check lifecycle behavior assertions
    m4_d003 = [i for i in ledger.get_period_line_items("2026-04") if i["employee_id"] == "D003"][0]
    m5_d003 = [i for i in ledger.get_period_line_items("2026-05") if i["employee_id"] == "D003"][0]
    m7_d010 = [i for i in ledger.get_period_line_items("2026-07") if i["employee_id"] == "D010"][0]
    m8_d010 = [i for i in ledger.get_period_line_items("2026-08") if i["employee_id"] == "D010"][0]
    m9_d005 = [i for i in ledger.get_period_line_items("2026-09") if i["employee_id"] == "D005"][0]
    m9_d001 = [i for i in ledger.get_period_line_items("2026-09") if i["employee_id"] == "D001"][0]
    m3_d022 = [i for i in ledger.get_period_line_items("2026-03") if i["employee_id"] == "D022"][0]
    w2_map = {w["employee_id"]: w for w in w2_rows}

    lifecycle_ok = (
        m4_d003["state"] == "TX"
        and m5_d003["state"] == "CA"
        and Decimal(m5_d003["fixed_paid"]) > Decimal(m4_d003["fixed_paid"])
        and m7_d010["compliant"] == 0  # insurance expired 2026-06-30
        and m8_d010["compliant"] == 1  # renewed 2026-08-05
        and m9_d005["compliant"] == 0  # late vehicle swap >30d
        and Decimal(m9_d001["ca_2802_true_up"]) == Decimal("420.00")
        and Decimal(m3_d022["substantiated_miles"]) == Decimal("0.00")  # rejected >60d trip
        and Decimal(w2_map["D020"]["taxable_noncompliant_excess"]) > Decimal("0.00")  # Month 12 annual mileage cliff
        and Decimal(w2_map["D021"]["taxable_high_mileage_wages"]) == Decimal("144.00")  # (19200-18000)*0.12
    )

    # Export Gusto, ADP, Rippling, balanced GL Journal, W-2 CSV, and 52 PDFs
    gl_balanced = True
    gl_total_debits = "0.00"
    exports_ok = True
    pdfs_readable = 0
    if generate_artifacts:
        assert root is not None
        exp_dir = root / "exports"
        m9_items = ledger.get_period_line_items("2026-09")
        gusto_path = export_gusto_csv(m9_items, exp_dir / "gusto_2026-09.csv")
        adp_path = export_adp_csv(m9_items, exp_dir / "adp_2026-09.csv")
        rippling_path = export_rippling_csv(m9_items, exp_dir / "rippling_2026-09.csv")
        gl_res = export_gl_journal_csv(m9_items, "2026-09", exp_dir / "gl_2026-09.csv")
        w2_path = export_w2_box12l_csv(w2_rows, 2026, exp_dir / "w2_box12l_2026.csv")

        plan_pdf = render_plan_document_pdf(
            prog,
            f"# {prog.program_name}\nIRS Rev. Proc. 2019-46 Section 6 Accountable Plan\nTax Year {prog.tax_year}\n",
            exp_dir / "plan_document.pdf",
        )
        binder_pdf = render_cpa_signoff_binder_pdf(
            prog, w2_rows, q941s, base_store.manifest_sha256, exp_dir / "cpa_signoff_binder.pdf"
        )
        sec607_pdfs = [
            render_section_607_pdf(prog, w, exp_dir / "607" / f"section_607_{w['employee_id']}.pdf")
            for w in w2_rows
        ]

        # Verify PDFs via PyMuPDF
        pdfs_to_check = [plan_pdf, binder_pdf] + sec607_pdfs
        for pdf_p in pdfs_to_check:
            doc = pymupdf.open(str(pdf_p))
            txt = "".join(page.get_text("text") for page in doc)
            doc.close()
            if txt.strip():
                pdfs_readable += 1

        gl_balanced = bool(gl_res["balanced"])
        gl_total_debits = str(gl_res["total_debits"])
        exports_ok = (
            gl_balanced
            and gusto_path.exists()
            and adp_path.exists()
            and rippling_path.exists()
            and w2_path.exists()
            and pdfs_readable == 52
        )

    all_passed = (
        len(all_items) == 600
        and len(w2_rows) == 50
        and immutability_enforced
        and tieout_drift == Decimal("0.00")
        and lifecycle_ok
        and exports_ok
    )

    return {
        "drivers": len(employees),
        "months_closed": len(closes),
        "monthly_line_items": len(all_items),
        "immutability_enforced": immutability_enforced,
        "lifecycle_events_ok": lifecycle_ok,
        "w2_tieout_drift": str(tieout_drift),
        "annual_total_paid": str(sum_w2_paid),
        "annual_w2_box12l_nontaxable": str(sum_w2_12l),
        "annual_w2_taxable_wages": str(sum_w2_tx),
        "gl_balanced": gl_balanced,
        "gl_total_debits": gl_total_debits,
        "pdfs_verified": pdfs_readable,
        "all_passed": all_passed,
    }

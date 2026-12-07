"""Outside Judge 2: 10x10 AAA Your Driving Costs Benchmark, latency (<5s), and deterministic replay."""

from __future__ import annotations

from pathlib import Path

from openfavr.audit_pack import build_audit_pack
from openfavr.data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotStore
from openfavr.io_helpers import load_declarations_json, load_program_config, load_roster_csv
from openfavr.judges import run_benchmark_judge
from openfavr.mileage_validator import parse_mileage_csv


def test_judge_2_aaa_benchmark_10x10() -> None:
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    report = run_benchmark_judge(store)
    print(f"\n[Judge 2 AAA Benchmark] Matrix pairs={report['matrix_pairs_computed']}")
    for cls_name, info in report["classes"].items():
        print(
            f"  {cls_name}: OpenFAVR=${info['openfavr_favr_eligible_cpm']}/mi vs "
            f"AAA_FAVR=${info['aaa_favr_eligible_cpm']}/mi (AAA_raw=${info['aaa_raw_total_incl_finance_cpm']}/mi) "
            f"-> variance {info['variance_vs_aaa_favr_pct']}"
        )
    assert report["matrix_pairs_computed"] == 100
    assert report["passed"] is True


def test_audit_pack_speed_and_byte_determinism(tmp_path: Path) -> None:
    demo = Path(__file__).resolve().parents[1] / "examples" / "demo_fleet"
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    program = load_program_config(demo / "program.yaml")
    employees = load_roster_csv(demo / "roster.csv")
    declarations = load_declarations_json(demo / "declarations.json")
    trips = parse_mileage_csv(demo / "mileage_logs.csv")

    pack1 = build_audit_pack(program, employees, declarations, trips, store, tmp_path / "run1", deterministic=True)
    pack2 = build_audit_pack(program, employees, declarations, trips, store, tmp_path / "run2", deterministic=True)

    print(f"\n[Audit Pack Reproducibility] Run1={pack1.elapsed_seconds}s, Run2={pack2.elapsed_seconds}s, Files={len(pack1.files)}")
    assert pack1.elapsed_seconds < 5.0
    assert pack2.elapsed_seconds < 5.0
    assert pack1.files == pack2.files

"""Outside Judge 3: 12-month synthetic fleet shock replay & penny-accurate payroll split."""

from __future__ import annotations

from openfavr.data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotStore
from openfavr.judges import run_audit_replay_judge


def test_judge_3_twelve_month_audit_replay() -> None:
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    report = run_audit_replay_judge(store)
    print(f"\n[Judge 3 Audit Replay] {report}")
    assert report["penny_invariant_ok"] is True
    assert report["passed"] is True

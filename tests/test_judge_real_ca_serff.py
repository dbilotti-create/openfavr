"""Outside Judge 7 (Real Data): Approved California SERFF manuals + 2026 CDI Survey LOOCV."""

from __future__ import annotations

from pathlib import Path

import pytest

from openfavr.openratebook.judges import run_real_ca_serff_judge


RAW_CA_DIR = Path(__file__).resolve().parents[1] / "data" / "raw_filings" / "CA"


@pytest.mark.skipif(not RAW_CA_DIR.exists(), reason="Real CA SERFF filings directory not present")
def test_judge_7_real_ca_serff_and_cdi_loocv(tmp_path: Path) -> None:
    res = run_real_ca_serff_judge(raw_ca_dir=RAW_CA_DIR, work_dir=tmp_path)
    print(
        f"\n[Judge 7 Real CA SERFF] unique_zips={res['unique_ca_zips']}, "
        f"rows={res['total_zip_class_rows']}, "
        f"spatial_anomalies={res['spatial_continuity']['anomaly_count']}, "
        f"demo_shift={res['demo_fleet_ca_shift']}"
    )
    for serff_id, metrics in res["calibration_and_loocv"]["carriers"].items():
        print(
            f"  {serff_id}: zips={metrics['zip_count']}, r={metrics['pearson_r']}, "
            f"loocv_median_ape={metrics['loocv_median_ape_pct']}%"
        )
    comp = res["calibration_and_loocv"]["composite_vs_cdi_48carrier_median"]
    print(
        f"  3-Carrier Composite vs 48-Carrier CDI 2026: r={comp['pearson_r']}, "
        f"loocv_median_ape={comp['loocv_median_ape_pct']}%"
    )
    assert res["extraction_ok"] is True
    assert res["loocv_ok"] is True
    assert res["spatial_continuity"]["passed"] is True
    assert res["integration_ok"] is True
    assert res["all_passed"] is True

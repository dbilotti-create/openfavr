"""ZCTA spatial continuity validator and State DOI statistical cross-check."""

from __future__ import annotations

from decimal import Decimal
from statistics import median
from typing import Any

from scipy.stats import pearsonr

from ..models import q_cent, q_four
from .models import SpatialAnomaly, SpatialValidationReport
from .store import OpenRatebookStore


def validate_spatial_continuity(
    store: OpenRatebookStore,
    state: str,
    vehicle_class: str = "compact_suv",
    max_neighbor_ratio: Decimal = Decimal("3.00"),
) -> SpatialValidationReport:
    """Detect sudden geographic jumps (>3x vs ZCTA neighbor median) caused by extraction/OCR bugs."""
    st = state.strip().upper()
    all_zips = store.get_all_zips(st)

    # Load neighbor graph directly from store
    with store._connect() as conn:
        rows = conn.execute(
            "SELECT zip_code, neighbor_zip FROM zcta_neighbors WHERE state = ?", (st,)
        ).fetchall()
    adj: dict[str, list[str]] = {}
    for r in rows:
        adj.setdefault(r["zip_code"], []).append(r["neighbor_zip"])

    exact_count = 0
    fallback_count = 0
    anomalies: list[SpatialAnomaly] = []

    resolved: dict[str, Decimal] = {}
    for zc in all_zips:
        res = store.lookup_zip(st, zc, vehicle_class)
        if res is None:
            continue
        resolved[zc] = res.annual_premium
        if res.granularity == "serff_zip_filed":
            exact_count += 1
        else:
            fallback_count += 1

    for zc, prem in resolved.items():
        neighbors = [resolved[nz] for nz in adj.get(zc, []) if nz in resolved]
        if not neighbors:
            continue
        med = Decimal(str(median([float(n) for n in neighbors])))
        if med <= Decimal("0") or prem <= Decimal("0"):
            continue
        ratio = max(prem / med, med / prem)
        if ratio > max_neighbor_ratio:
            anomalies.append(
                SpatialAnomaly(
                    zip_code=zc,
                    state=st,
                    premium=q_cent(prem),
                    neighbor_median=q_cent(med),
                    ratio=q_four(ratio),
                    severity="ERROR",
                )
            )

    return SpatialValidationReport(
        state=st,
        total_zips_checked=len(resolved),
        exact_zip_count=exact_count,
        fallback_zip_count=fallback_count,
        anomaly_count=len(anomalies),
        anomalies=anomalies,
        passed=len(anomalies) == 0,
    )


def cross_check_against_doi_survey(
    store: OpenRatebookStore,
    survey_zip_premiums: dict[str, Decimal],
    state: str = "CA",
    vehicle_class: str = "compact_suv",
) -> dict[str, Any]:
    """Compare market-share-weighted ZIP rates against an independent State DOI survey."""
    preds: list[float] = []
    targets: list[float] = []
    abs_pct_errors: list[float] = []
    per_zip: list[dict[str, str]] = []

    for zc, expected in sorted(survey_zip_premiums.items()):
        res = store.lookup_zip(state, zc, vehicle_class)
        if res is None:
            continue
        p = float(res.annual_premium)
        t = float(expected)
        ape = abs(p - t) / t * 100.0
        preds.append(p)
        targets.append(t)
        abs_pct_errors.append(ape)
        per_zip.append(
            {
                "zip_code": zc,
                "openratebook": f"{p:.2f}",
                "doi_survey": f"{t:.2f}",
                "abs_pct_error": f"{ape:.2f}%",
            }
        )

    if len(preds) < 2:
        raise ValueError("Need at least 2 matched ZIPs for Pearson correlation.")

    r_val = float(pearsonr(preds, targets).statistic)
    mape = float(median(abs_pct_errors))
    mean_ape = float(sum(abs_pct_errors) / len(abs_pct_errors))
    max_ape = float(max(abs_pct_errors))

    return {
        "matched_zip_count": len(preds),
        "pearson_r": round(r_val, 4),
        "median_ape_pct": round(mape, 2),
        "mean_ape_pct": round(mean_ape, 2),
        "max_ape_pct": round(max_ape, 2),
        "sample_comparisons": per_zip[:5],
    }

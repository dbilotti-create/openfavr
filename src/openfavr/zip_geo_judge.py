"""Outside Judge 18: 100% US ZIP Census ZCTA + OMB CBSA Backbone & Local Sales Tax Verification."""

from __future__ import annotations

import tempfile
from decimal import Decimal
from pathlib import Path
from typing import Any

from .data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotStore
from .web import api_zip_lookup, app


def run_zip_geo_backbone_judge(work_dir: Path | str | None = None) -> dict[str, Any]:
    """Run Outside Judge 18 verifying 33k+ ZCTAs, 51 jurisdictions, PO-box SCF fallback, cKDTree, and sales tax."""
    if work_dir is None:
        with tempfile.TemporaryDirectory(prefix="openfavr_judge18_") as tmp:
            return _run_in_dir(Path(tmp))
    return _run_in_dir(Path(work_dir))


def _run_in_dir(root: Path) -> dict[str, Any]:
    checks: dict[str, dict[str, Any]] = {}
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR, verify=True)
    geo = store.zip_geo
    assert geo is not None, "UsZipGeoIndex failed to load from snapshot_dir"

    # Judge 18A: Real Census Scale & 51-Jurisdiction Coverage
    zcta_count = len(geo.records)
    states = {r.state for r in geo.records.values()}
    metro_cbsas = {k for k, v in geo.cbsa_catalog.items() if v.get("metro_type") == "Metropolitan"}
    gz_size = (Path(DEFAULT_SNAPSHOT_DIR) / "us_zip_cbsa_2024.csv.gz").stat().st_size

    checks["judge_18a_census_scale"] = {
        "passed": (
            zcta_count >= 33000
            and len(states) == 51
            and len(metro_cbsas) >= 380
            and gz_size < 2_000_000
        ),
        "zcta_count": zcta_count,
        "state_jurisdictions": len(states),
        "metropolitan_cbsa_count": len(metro_cbsas),
        "total_cbsa_count": len(geo.cbsa_catalog),
        "compressed_csv_bytes": gz_size,
    }

    # Judge 18B: Suburban, Small-MSA, Rural & PO-Box Full-ZIP Resolution
    targets = [
        ("Palo Alto", "CA", "94301"),
        ("Plano", "TX", "75024"),
        ("Hoboken", "NJ", "07030"),
        ("Boise", "ID", "83702"),
        ("Plentywood", "MT", "59254"),
        ("San Francisco PO Box", "CA", "94120"),
    ]
    resolved_rows: dict[str, dict[str, str]] = {}
    for city, st, zc in targets:
        prem, gran, _unc, cits = store.get_insurance_estimate_with_citations(city, st, "compact_suv", zc)
        resolved_rows[zc] = {"granularity": gran, "annual_premium": str(prem), "citation": "|".join(cits)}

    pobox_res = geo.resolve_zip("94120", state="CA")
    passed_18b = (
        all(r["granularity"] == "cbsa_zip_adjusted" for r in resolved_rows.values())
        and Decimal(resolved_rows["07030"]["annual_premium"]) > Decimal(resolved_rows["59254"]["annual_premium"])
        and pobox_res is not None
        and pobox_res[1] == "scf_prefix_fallback"
        and pobox_res[0].state == "CA"
    )
    checks["judge_18b_suburban_rural_pobox_resolution"] = {
        "passed": passed_18b,
        "resolved": resolved_rows,
        "pobox_94120_match_type": pobox_res[1] if pobox_res else None,
        "pobox_94120_resolved_zcta": pobox_res[0].zip_code if pobox_res else None,
    }

    # Judge 18C: Real Geographic cKDTree Nearest-ZCTA Neighbors
    neighbors = geo.nearest_zctas("94107", k=5, same_state=True)
    passed_18c = (
        len(neighbors) == 5
        and all(n["state"] == "CA" and 0.1 < float(n["distance_miles"]) <= 5.0 for n in neighbors)
    )
    checks["judge_18c_ckdtree_nearest_zctas"] = {
        "passed": passed_18c,
        "sf_94107_neighbors": neighbors,
    }

    # Judge 18D: County & Custom CSV Local Sales Tax + Web Endpoint
    local_store = SnapshotStore(DEFAULT_SNAPSHOT_DIR, verify=True, apply_local_sales_tax=True)
    il_tax, il_prop, il_cit = local_store.get_dmv_and_tax("IL", Decimal("31500.00"), 4, zip_code="60607")
    ca_tax, ca_prop, ca_cit = local_store.get_dmv_and_tax("CA", Decimal("31500.00"), 4, zip_code="90012")
    default_il_tax, _, _ = store.get_dmv_and_tax("IL", Decimal("31500.00"), 4, zip_code="60607")

    custom_tax_csv = root / "zip_tax.csv"
    custom_tax_csv.write_text("zip_code,combined_rate\n94301,0.09125\n", encoding="utf-8")
    custom_store = SnapshotStore(DEFAULT_SNAPSHOT_DIR, verify=True, local_sales_tax_csv=custom_tax_csv)
    pa_rate, pa_cit = custom_store.get_local_sales_tax_rate("CA", zip_code="94301")

    web_zip = api_zip_lookup("94301", neighbors=5)
    openapi_paths = set(app.openapi().get("paths", {}).keys())

    passed_18d = (
        il_tax > default_il_tax
        and "Cook County" in il_cit
        and "Los Angeles County" in ca_cit
        and pa_rate == Decimal("0.09125")
        and web_zip["resolved_zcta"] == "94301"
        and len(web_zip["nearest_zctas"]) == 5
        and "/api/zip/{zip_code}" in openapi_paths
    )
    checks["judge_18d_local_sales_tax_and_api"] = {
        "passed": passed_18d,
        "il_60607_default_annual_tax": str(default_il_tax),
        "il_60607_local_annual_tax": str(il_tax),
        "ca_90012_local_annual_tax": str(ca_tax),
        "custom_csv_94301_rate": str(pa_rate),
        "web_api_94301_cbsa": web_zip["cbsa_title"],
    }

    return {
        "all_passed": all(c["passed"] for c in checks.values()),
        "checks": checks,
    }

"""Automated quarterly public data snapshot refresh pipeline (EIA, BLS) with SHA-256 sealing."""

from __future__ import annotations

import json
import shutil
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

import httpx

from .data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotStore, build_snapshot_manifest
from .models import q_four

HttpGetFn = Callable[[str, dict[str, Any], float], dict[str, Any]]
HttpPostFn = Callable[[str, dict[str, Any], float], dict[str, Any]]

EIA_GASOLINE_AREA_MAP: dict[str, tuple[str, str]] = {
    "NUS": ("national", "national_regular"),
    "R10": ("padd", "PADD_1"),
    "R1X": ("padd", "PADD_1A"),
    "R1Y": ("padd", "PADD_1B"),
    "R1Z": ("padd", "PADD_1C"),
    "R20": ("padd", "PADD_2"),
    "R30": ("padd", "PADD_3"),
    "R40": ("padd", "PADD_4"),
    "R50": ("padd", "PADD_5"),
    "R5XCA": ("padd", "PADD_5_EX_CA"),
    "SCA": ("state", "CA"),
    "SNY": ("state", "NY"),
    "STX": ("state", "TX"),
}


def _default_http_get(url: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
    resp = httpx.get(url, params=params, timeout=timeout)
    resp.raise_for_status()
    return dict(resp.json())


def _default_http_post(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    resp = httpx.post(url, json=payload, timeout=timeout)
    resp.raise_for_status()
    return dict(resp.json())


def fetch_eia_retail_gasoline(
    api_key: str,
    http_get: HttpGetFn | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Fetch most recent weekly retail regular gasoline prices from EIA API v2."""
    if not api_key.strip():
        raise ValueError("EIA API key is required for live EIA gasoline refresh")
    getter = http_get or _default_http_get
    url = "https://api.eia.gov/v2/petroleum/pri/gnd/data/"
    params: dict[str, Any] = {
        "api_key": api_key.strip(),
        "frequency": "weekly",
        "data[0]": "value",
        "facets[product][]": "EPMR",
        "facets[process][]": "PTE",
        "facets[duoarea][]": list(EIA_GASOLINE_AREA_MAP.keys()),
        "sort[0][column]": "period",
        "sort[0][direction]": "desc",
        "length": 200,
    }
    raw = getter(url, params, timeout)
    rows = raw.get("response", {}).get("data", [])
    if not rows:
        raise RuntimeError("EIA API v2 returned no gasoline price observations")

    latest_by_area: dict[str, tuple[str, str]] = {}
    for row in rows:
        area = str(row.get("duoarea", "")).strip()
        period = str(row.get("period", "")).strip()
        val = row.get("value")
        if area not in EIA_GASOLINE_AREA_MAP or not period or val is None:
            continue
        prev = latest_by_area.get(area)
        if prev is None or period > prev[0]:
            latest_by_area[area] = (period, f"{Decimal(str(val)):.3f}")

    padd_regular: dict[str, str] = {}
    monitored_states: dict[str, str] = {}
    national_regular = ""
    week_ending = ""

    for area, (period, price_str) in latest_by_area.items():
        if period > week_ending:
            week_ending = period
        kind, target = EIA_GASOLINE_AREA_MAP[area]
        if kind == "national":
            national_regular = price_str
        elif kind == "padd":
            padd_regular[target] = price_str
        elif kind == "state":
            monitored_states[target] = price_str

    return {
        "week_ending": week_ending,
        "national_regular": national_regular,
        "padd_regular": padd_regular,
        "monitored_states_regular": monitored_states,
    }


def fetch_bls_cpi_series(
    series_ids: list[str],
    start_year: int,
    end_year: int,
    registration_key: str | None = None,
    http_post: HttpPostFn | None = None,
    timeout: float = 15.0,
) -> dict[str, list[dict[str, Any]]]:
    """Fetch BLS Public API v2 CPI time-series observations sorted chronologically."""
    poster = http_post or _default_http_post
    url = "https://api.bls.gov/publicAPI/v2/timeseries/data/"
    body: dict[str, Any] = {
        "seriesid": series_ids,
        "startyear": str(start_year),
        "endyear": str(end_year),
    }
    if registration_key and registration_key.strip():
        body["registrationkey"] = registration_key.strip()

    raw = poster(url, body, timeout)
    status = str(raw.get("status", ""))
    if status != "REQUEST_SUCCEEDED":
        raise RuntimeError(f"BLS Public API returned status '{status}': {raw.get('message')}")

    out: dict[str, list[dict[str, Any]]] = {}
    for series in raw.get("Results", {}).get("series", []):
        sid = str(series.get("seriesID", "")).strip()
        obs: list[dict[str, Any]] = []
        for item in series.get("data", []):
            period = str(item.get("period", "")).strip()
            if not period.startswith("M") or period == "M13":
                continue
            obs.append(
                {
                    "year": int(item["year"]),
                    "period": period,
                    "value": str(item["value"]),
                }
            )
        obs.sort(key=lambda o: (o["year"], o["period"]))
        out[sid] = obs
    return out


def build_quarterly_snapshot(
    base_snapshot_dir: Path | str = DEFAULT_SNAPSHOT_DIR,
    target_snapshot_dir: Path | str = "data/snapshots/2027-q1",
    snapshot_id: str = "2027-q1",
    eia_api_key: str | None = None,
    bls_api_key: str | None = None,
    live: bool = False,
    eia_override: dict[str, Any] | None = None,
    bls_override: dict[str, list[dict[str, Any]]] | None = None,
    http_get: HttpGetFn | None = None,
    http_post: HttpPostFn | None = None,
) -> dict[str, Any]:
    """Create a refreshed, SHA-256 sealed quarterly snapshot directory and verify it."""
    base = Path(base_snapshot_dir)
    target = Path(target_snapshot_dir)
    target.mkdir(parents=True, exist_ok=True)

    for item in base.iterdir():
        if item.is_file() and item.name != "manifest.json":
            shutil.copy2(item, target / item.name)

    base_manifest = json.loads((base / "manifest.json").read_text(encoding="utf-8"))
    old_fuel_filename = str(base_manifest.get("fuel_file", "eia_fuel_2026_11_30.json"))
    fuel_path = target / old_fuel_filename
    fuel_data = json.loads(fuel_path.read_text(encoding="utf-8"))

    # 1. EIA Weekly Retail Gasoline update
    eia_update = eia_override
    if eia_update is None and live and eia_api_key:
        eia_update = fetch_eia_retail_gasoline(eia_api_key, http_get=http_get)

    active_fuel_filename = old_fuel_filename
    if eia_update:
        week_ending = str(eia_update.get("week_ending") or fuel_data["week_ending"])
        fuel_data["week_ending"] = week_ending
        if eia_update.get("national_regular"):
            fuel_data["national_regular"] = str(eia_update["national_regular"])
        if eia_update.get("padd_regular"):
            fuel_data["padd_regular"].update({k: str(v) for k, v in eia_update["padd_regular"].items()})
        if eia_update.get("monitored_states_regular"):
            fuel_data["monitored_states_regular"].update(
                {k: str(v) for k, v in eia_update["monitored_states_regular"].items()}
            )
        new_fuel_filename = f"eia_fuel_{week_ending.replace('-', '_')}.json"
        if new_fuel_filename != old_fuel_filename and fuel_path.exists():
            fuel_path.unlink()
        active_fuel_filename = new_fuel_filename
        (target / active_fuel_filename).write_bytes((json.dumps(fuel_data, indent=2) + "\n").encode("utf-8"))

    # 2. BLS CPI Insurance (CUUR0000SETE) & Maintenance (CUUR0000SETD) update
    bls_series = bls_override
    if bls_series is None and live:
        cur_yr = date.today().year
        bls_series = fetch_bls_cpi_series(
            ["CUUR0000SETE", "CUUR0000SETD"],
            start_year=max(2023, cur_yr - 3),
            end_year=cur_yr,
            registration_key=bls_api_key,
            http_post=http_post,
        )

    naic_path = target / "naic_insurance.json"
    naic_data = json.loads(naic_path.read_text(encoding="utf-8"))
    ins_cpi = naic_data.setdefault("bls_cpi_auto_insurance", {})

    if bls_series and bls_series.get("CUUR0000SETE"):
        sete_obs = bls_series["CUUR0000SETE"]
        latest_sete = sete_obs[-1]
        avg_2023 = Decimal(str(ins_cpi.get("avg_2023", "716.01")))
        latest_val = Decimal(str(latest_sete["value"]))
        latest_factor = q_four(latest_val / avg_2023)
        ins_cpi["latest_period"] = f"{latest_sete['year']}-{latest_sete['period']}"
        ins_cpi["latest_value"] = str(latest_val)
        ins_cpi["latest_factor"] = str(latest_factor)
        ins_cpi["factor_2023_to_oct_2026"] = str(latest_factor)
        naic_path.write_bytes((json.dumps(naic_data, indent=2) + "\n").encode("utf-8"))

    if bls_series and len(bls_series.get("CUUR0000SETD", [])) >= 2:
        setd_obs = bls_series["CUUR0000SETD"]
        maint_path = target / "bls_maintenance.json"
        maint_data = json.loads(maint_path.read_text(encoding="utf-8"))
        prev_cpi = maint_data.get("bls_cpi_maintenance", {})
        if "anchor_base_per_mile_by_class" not in maint_data:
            maint_data["anchor_base_per_mile_by_class"] = dict(maint_data["base_per_mile_by_class"])
        anchor_map = maint_data["anchor_base_per_mile_by_class"]
        anchor_cpi = Decimal(str(prev_cpi.get("anchor_cpi_value") or setd_obs[0]["value"]))
        anchor_period = str(prev_cpi.get("base_period") or f"{setd_obs[0]['year']}-{setd_obs[0]['period']}")
        latest_setd = Decimal(str(setd_obs[-1]["value"]))
        if anchor_cpi > Decimal("0"):
            maint_factor = q_four(latest_setd / anchor_cpi)
            maint_data["bls_cpi_maintenance"] = {
                "series_id": "CUUR0000SETD",
                "base_period": anchor_period,
                "anchor_cpi_value": str(anchor_cpi),
                "latest_period": f"{setd_obs[-1]['year']}-{setd_obs[-1]['period']}",
                "latest_cpi_value": str(latest_setd),
                "factor": str(maint_factor),
            }
            for vcls, anchor_rate in list(anchor_map.items()):
                maint_data["base_per_mile_by_class"][vcls] = str(q_four(Decimal(str(anchor_rate)) * maint_factor))
            maint_path.write_bytes((json.dumps(maint_data, indent=2) + "\n").encode("utf-8"))

    # 3. Seal manifest.json and immediately verify
    build_snapshot_manifest(target, snapshot_id=snapshot_id, fuel_file=active_fuel_filename)
    verified = SnapshotStore(target, verify=True)

    return {
        "snapshot_id": verified.snapshot_id,
        "target_dir": str(target.resolve()),
        "fuel_file": active_fuel_filename,
        "fuel_week_ending": verified.eia_fuel["week_ending"],
        "bls_insurance_latest_factor": str(
            verified.naic_insurance.get("bls_cpi_auto_insurance", {}).get(
                "latest_factor",
                verified.naic_insurance.get("bls_cpi_auto_insurance", {}).get("factor_2023_to_oct_2026", "1.00"),
            )
        ),
        "manifest_sha256": verified.manifest_sha256,
        "verified": True,
    }

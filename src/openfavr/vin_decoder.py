"""Zero-key NHTSA vPIC VIN decoder, persistent cache, and §6.05(5)/§6.06 declaration verifier."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, Field

from .data_loader import SnapshotStore
from .db import open_db_connection
from .dec_page_parser import validate_vin_check_digit
from .models import q_cent

NHTSA_VPIC_BASE_URL = "https://vpic.nhtsa.dot.gov/api/vehicles"


def _norm_token(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()


def normalize_fuel_type(
    fuel_primary: str,
    fuel_secondary: str = "",
    electrification_level: str = "",
) -> str:
    """Map NHTSA vPIC fuel & electrification strings into OpenFAVR canonical fuel categories."""
    p = (fuel_primary or "").lower()
    s = (fuel_secondary or "").lower()
    e = (electrification_level or "").lower()
    if "bev" in e or ("electric" in p and "hybrid" not in e and not s):
        return "ev"
    if "phev" in e or "hev" in e or "hybrid" in e or "electric" in s or "hybrid" in p:
        return "hybrid"
    if "diesel" in p:
        return "diesel"
    if "gasoline" in p or "flex" in p or "ffv" in p:
        return "gasoline"
    if "electric" in p:
        return "ev"
    return p.strip()


class VinDecodeResult(BaseModel):
    """Normalized vehicle decode record returned from NHTSA vPIC or local persistent cache."""

    vin: str
    vin_valid_check_digit: bool
    model_year: int | None = None
    make: str = ""
    model: str = ""
    trim: str = ""
    body_class: str = ""
    fuel_type: str = ""
    fuel_type_raw: str = ""
    electrification_level: str = ""
    drive_type: str = ""
    error_code: str = ""
    source: str = "nhtsa_vpic"
    cached: bool = False
    matched_epa_vehicle_id: str | None = None
    estimated_cost_as_new: Decimal | None = None
    raw: dict[str, Any] = Field(default_factory=dict)


def match_epa_catalog_vehicle(
    decoded: VinDecodeResult,
    store: SnapshotStore,
) -> tuple[str | None, Decimal | None]:
    """Match a decoded VIN against SnapshotStore EPA vehicles for MSRP/cost_as_new basis lookup."""
    d_make = _norm_token(decoded.make)
    d_model = _norm_token(decoded.model)
    if not d_make or not d_model:
        return None, None

    best_score = -1
    best_id: str | None = None
    best_msrp: Decimal | None = None

    d_tokens = set(d_model.split())
    for vid, veh in store.vehicles.items():
        v_make = _norm_token(veh.make)
        v_model = _norm_token(veh.model)
        if v_make != d_make:
            continue
        score = 0
        if v_model == d_model:
            score += 100
        elif d_model in v_model or v_model in d_model:
            score += 75
        else:
            v_tokens = set(v_model.split())
            overlap = len(d_tokens & v_tokens)
            if overlap == 0:
                continue
            score += overlap * 30

        v_fuel = "ev" if veh.fuel_type == "electric" else veh.fuel_type.lower()
        if decoded.fuel_type and v_fuel == decoded.fuel_type:
            score += 25
        elif decoded.fuel_type == "hybrid" and v_fuel == "gasoline":
            score += 5
        elif decoded.fuel_type == "ev" and v_fuel != "ev":
            score -= 40

        if decoded.model_year is not None:
            score -= min(10, abs(veh.year - decoded.model_year))

        if score > best_score:
            best_score = score
            best_id = vid
            best_msrp = q_cent(veh.msrp)

    if best_score < 20:
        return None, None
    return best_id, best_msrp


def cross_check_declaration_against_vpic(
    decoded: VinDecodeResult,
    *,
    declared_make: str,
    declared_model: str,
    declared_year: int,
    declared_fuel_type: str | None = None,
    standard_auto_cost: Decimal | None = None,
    declared_cost_as_new: Decimal | None = None,
) -> dict[str, Any]:
    """Cross-check an employee §6.06 vehicle declaration against NHTSA vPIC + §6.05(5) basis."""
    issues: list[str] = []
    if not decoded.vin_valid_check_digit:
        issues.append("VIN_INVALID_CHECK_DIGIT")

    if decoded.model_year is not None and int(decoded.model_year) != int(declared_year):
        issues.append(
            f"VIN_YEAR_MISMATCH: vPIC={decoded.model_year} vs declared={declared_year}"
        )

    d_make = _norm_token(decoded.make)
    decl_make = _norm_token(declared_make)
    if d_make and decl_make and d_make != decl_make:
        issues.append(f"VIN_MAKE_MISMATCH: vPIC={decoded.make} vs declared={declared_make}")

    d_model = _norm_token(decoded.model)
    decl_model = _norm_token(declared_model)
    if d_model and decl_model:
        d_toks = set(d_model.split())
        decl_toks = set(decl_model.split())
        if not (d_model in decl_model or decl_model in d_model or (d_toks & decl_toks)):
            issues.append(f"VIN_MODEL_MISMATCH: vPIC={decoded.model} vs declared={declared_model}")

    if declared_fuel_type and decoded.fuel_type:
        norm_decl_fuel = normalize_fuel_type(declared_fuel_type)
        if (norm_decl_fuel == "ev") != (decoded.fuel_type == "ev"):
            issues.append(
                f"VIN_FUEL_TYPE_MISMATCH: vPIC={decoded.fuel_type} vs declared={norm_decl_fuel}"
            )

    basis_cost = declared_cost_as_new if declared_cost_as_new is not None else decoded.estimated_cost_as_new
    if standard_auto_cost is not None and basis_cost is not None:
        floor_90 = q_cent(Decimal(standard_auto_cost) * Decimal("0.90"))
        if q_cent(basis_cost) < floor_90:
            issues.append(
                f"VIN_COST_BELOW_90_PCT: basis={q_cent(basis_cost)} < 90%_floor={floor_90}"
            )

    return {
        "verified": len(issues) == 0,
        "issues": issues,
        "vin": decoded.vin,
        "matched_epa_vehicle_id": decoded.matched_epa_vehicle_id,
        "estimated_cost_as_new": str(decoded.estimated_cost_as_new) if decoded.estimated_cost_as_new is not None else None,
        "decoded": decoded.model_dump(mode="json"),
    }


def _row_to_result(
    vin: str,
    raw: dict[str, Any],
    *,
    cached: bool,
    source: str,
    store: SnapshotStore | None = None,
) -> VinDecodeResult:
    year_raw = str(raw.get("ModelYear") or "").strip()
    model_year = int(year_raw) if year_raw.isdigit() else None
    fuel_primary = str(raw.get("FuelTypePrimary") or "").strip()
    fuel_secondary = str(raw.get("FuelTypeSecondary") or "").strip()
    elec = str(raw.get("ElectrificationLevel") or "").strip()
    fuel_norm = normalize_fuel_type(fuel_primary, fuel_secondary, elec)
    result = VinDecodeResult(
        vin=vin,
        vin_valid_check_digit=validate_vin_check_digit(vin),
        model_year=model_year,
        make=str(raw.get("Make") or "").strip(),
        model=str(raw.get("Model") or "").strip(),
        trim=str(raw.get("Trim") or "").strip(),
        body_class=str(raw.get("BodyClass") or "").strip(),
        fuel_type=fuel_norm,
        fuel_type_raw=fuel_primary,
        electrification_level=elec,
        drive_type=str(raw.get("DriveType") or "").strip(),
        error_code=str(raw.get("ErrorCode") or "").strip(),
        source=source,
        cached=cached,
        raw=dict(raw),
    )
    if store is not None:
        vid, est_msrp = match_epa_catalog_vehicle(result, store)
        result.matched_epa_vehicle_id = vid
        result.estimated_cost_as_new = est_msrp
    return result


class NhtsaVpicClient:
    """Dual-engine cached NHTSA vPIC VIN decoder client (zero API keys required)."""

    def __init__(
        self,
        db_target: Path | str | None = None,
        *,
        timeout: float = 10.0,
        base_url: str = NHTSA_VPIC_BASE_URL,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.db_target = db_target
        self.timeout = timeout
        self.base_url = base_url.rstrip("/")
        self._transport = transport
        if self.db_target is not None:
            self._ensure_cache_table()

    def _ensure_cache_table(self) -> None:
        assert self.db_target is not None
        with open_db_connection(self.db_target) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS vin_decode_cache (
                    vin TEXT PRIMARY KEY,
                    model_year INTEGER,
                    make TEXT NOT NULL,
                    model TEXT NOT NULL,
                    trim TEXT NOT NULL DEFAULT '',
                    body_class TEXT NOT NULL DEFAULT '',
                    fuel_type TEXT NOT NULL DEFAULT '',
                    drive_type TEXT NOT NULL DEFAULT '',
                    error_code TEXT NOT NULL DEFAULT '',
                    raw_json TEXT NOT NULL,
                    fetched_at_utc TEXT NOT NULL
                );
                """
            )

    def _get_cached(self, vin: str, store: SnapshotStore | None = None) -> VinDecodeResult | None:
        if self.db_target is None:
            return None
        with open_db_connection(self.db_target) as conn:
            row = conn.execute(
                "SELECT raw_json FROM vin_decode_cache WHERE vin = ?",
                (vin,),
            ).fetchone()
        if row is None:
            return None
        raw = json.loads(row["raw_json"])
        return _row_to_result(vin, raw, cached=True, source="vin_decode_cache", store=store)

    def _store_cache(self, res: VinDecodeResult) -> None:
        if self.db_target is None:
            return
        now_utc = datetime.now(timezone.utc).isoformat()
        raw_json = json.dumps(res.raw, sort_keys=True)
        with open_db_connection(self.db_target) as conn:
            conn.execute(
                """
                INSERT INTO vin_decode_cache (
                    vin, model_year, make, model, trim, body_class,
                    fuel_type, drive_type, error_code, raw_json, fetched_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (vin) DO UPDATE SET
                    model_year = EXCLUDED.model_year,
                    make = EXCLUDED.make,
                    model = EXCLUDED.model,
                    trim = EXCLUDED.trim,
                    body_class = EXCLUDED.body_class,
                    fuel_type = EXCLUDED.fuel_type,
                    drive_type = EXCLUDED.drive_type,
                    error_code = EXCLUDED.error_code,
                    raw_json = EXCLUDED.raw_json,
                    fetched_at_utc = EXCLUDED.fetched_at_utc
                """,
                (
                    res.vin,
                    res.model_year,
                    res.make,
                    res.model,
                    res.trim,
                    res.body_class,
                    res.fuel_type,
                    res.drive_type,
                    res.error_code,
                    raw_json,
                    now_utc,
                ),
            )

    def seed_records(self, raw_results: list[dict[str, Any]], *, source: str = "nhtsa_vpic_fixture") -> int:
        """Seed vin_decode_cache from pre-fetched NHTSA vPIC Results payloads."""
        count = 0
        for raw in raw_results:
            vin = str(raw.get("VIN") or "").strip().upper()
            if not vin:
                continue
            res = _row_to_result(vin, raw, cached=False, source=source)
            self._store_cache(res)
            count += 1
        return count

    def seed_cache_from_fixture(self, fixture_path: Path | str) -> int:
        """Seed vin_decode_cache from a JSON fixture file containing {'Results': [...]}."""
        payload = json.loads(Path(fixture_path).read_text(encoding="utf-8"))
        results = payload.get("Results", [])
        return self.seed_records(results, source=str(payload.get("source") or "nhtsa_vpic_fixture"))

    def decode_vin(
        self,
        vin: str,
        *,
        store: SnapshotStore | None = None,
        bypass_cache: bool = False,
    ) -> VinDecodeResult:
        """Decode a 17-character VIN using the persistent cache or live NHTSA vPIC API."""
        cleaned = vin.strip().upper()
        if not bypass_cache:
            cached = self._get_cached(cleaned, store=store)
            if cached is not None:
                return cached

        url = f"{self.base_url}/DecodeVinValuesExtended/{cleaned}?format=json"
        client_kwargs: dict[str, Any] = {"timeout": self.timeout}
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        with httpx.Client(**client_kwargs) as client:
            resp = client.get(url)
            resp.raise_for_status()
            data = resp.json()

        results = data.get("Results") or []
        raw = dict(results[0]) if results else {"VIN": cleaned, "ErrorCode": "NOT_FOUND"}
        raw.setdefault("VIN", cleaned)
        res = _row_to_result(cleaned, raw, cached=False, source="nhtsa_vpic_live", store=store)
        self._store_cache(res)
        return res

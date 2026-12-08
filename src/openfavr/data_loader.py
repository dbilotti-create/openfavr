"""Verified public data snapshot loader and optional live NHTSA/EPA helpers."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import yaml

from .models import StandardAutomobile
from .paths import resolve_snapshot_dir
from .zip_geo import UsZipGeoIndex, load_local_sales_tax_csv


class SnapshotIntegrityError(RuntimeError):
    """Raised when a snapshot file is missing or fails SHA-256 verification."""


DEFAULT_SNAPSHOT_DIR = resolve_snapshot_dir()

SNAPSHOT_DATA_FILES = [
    "irs_parameters.yaml",
    "eia_fuel_2026_11_30.json",
    "epa_vehicles.json",
    "bls_maintenance.json",
    "naic_insurance.json",
    "state_dmv_tax.yaml",
    "aaa_benchmarks_2025.json",
    "us_zip_cbsa_2024.csv.gz",
    "cbsa_catalog_2024.json",
    "county_sales_tax_overrides.json",
]


def sha256_file(path: Path) -> str:
    """Return hex SHA-256 digest of a file's raw bytes."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def build_snapshot_manifest(
    snapshot_dir: Path | str = DEFAULT_SNAPSHOT_DIR,
    snapshot_id: str = "2026-q4",
    fuel_file: str | None = None,
) -> Path:
    """Generate manifest.json with exact SHA-256 hashes for all snapshot datasets."""
    root = Path(snapshot_dir)
    data_files = [
        (fuel_file if (fuel_file and rel == "eia_fuel_2026_11_30.json") else rel)
        for rel in SNAPSHOT_DATA_FILES
    ]
    files_meta: dict[str, dict[str, Any]] = {}
    for rel in data_files:
        file_path = root / rel
        if not file_path.exists():
            raise FileNotFoundError(f"Snapshot dataset missing: {file_path}")
        files_meta[rel] = {
            "sha256": sha256_file(file_path),
            "bytes": file_path.stat().st_size,
        }
    manifest: dict[str, Any] = {
        "snapshot_id": snapshot_id,
        "schema_version": "1.0",
        "files": files_meta,
    }
    if fuel_file and fuel_file != "eia_fuel_2026_11_30.json":
        manifest["fuel_file"] = fuel_file
    manifest_path = root / "manifest.json"
    manifest_path.write_bytes((json.dumps(manifest, indent=2) + "\n").encode("utf-8"))
    return manifest_path


class SnapshotStore:
    """Read-only, SHA-256 verified accessor for a versioned public data snapshot."""

    def __init__(
        self,
        snapshot_dir: Path | str = DEFAULT_SNAPSHOT_DIR,
        verify: bool = True,
        ratebook_db: Path | str | None = None,
        apply_bls_insurance_cpi: bool = False,
        apply_local_sales_tax: bool = False,
        local_sales_tax_csv: Path | str | None = None,
    ) -> None:
        self.snapshot_dir = Path(snapshot_dir)
        manifest_path = self.snapshot_dir / "manifest.json"
        if not manifest_path.exists():
            raise SnapshotIntegrityError(f"Missing manifest.json in {self.snapshot_dir}")
        self.manifest_sha256 = sha256_file(manifest_path)
        self.manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.snapshot_id: str = self.manifest["snapshot_id"]
        self.apply_bls_insurance_cpi = apply_bls_insurance_cpi
        self.apply_local_sales_tax = apply_local_sales_tax
        if verify:
            self._verify_manifest()

        self.ratebook_store = None
        if ratebook_db is not None and Path(ratebook_db).exists():
            from .openratebook.store import OpenRatebookStore

            self.ratebook_store = OpenRatebookStore(ratebook_db)

        self._zip_geo_loaded = False
        self._zip_geo_cache: UsZipGeoIndex | None = None
        tax_json = self.snapshot_dir / "county_sales_tax_overrides.json"
        self.county_sales_tax_overrides: dict[str, dict[str, Any]] = (
            json.loads(tax_json.read_text(encoding="utf-8")).get("counties", {})
            if tax_json.exists()
            else {}
        )
        self._zip_sales_tax_overrides: dict[str, Decimal] = (
            load_local_sales_tax_csv(local_sales_tax_csv) if local_sales_tax_csv else {}
        )

        fuel_filename = str(self.manifest.get("fuel_file", "eia_fuel_2026_11_30.json"))
        self.irs_params = yaml.safe_load((self.snapshot_dir / "irs_parameters.yaml").read_text(encoding="utf-8"))
        self.eia_fuel = json.loads((self.snapshot_dir / fuel_filename).read_text(encoding="utf-8"))
        self.epa_vehicles_raw = json.loads((self.snapshot_dir / "epa_vehicles.json").read_text(encoding="utf-8"))
        self.bls_maintenance = json.loads((self.snapshot_dir / "bls_maintenance.json").read_text(encoding="utf-8"))
        self.naic_insurance = json.loads((self.snapshot_dir / "naic_insurance.json").read_text(encoding="utf-8"))
        self.state_dmv_tax = yaml.safe_load((self.snapshot_dir / "state_dmv_tax.yaml").read_text(encoding="utf-8"))
        self.aaa_benchmarks = json.loads((self.snapshot_dir / "aaa_benchmarks_2025.json").read_text(encoding="utf-8"))

        self.vehicles: dict[str, StandardAutomobile] = {
            v["id"]: StandardAutomobile(**v) for v in self.epa_vehicles_raw["vehicles"]
        }

    @property
    def zip_geo(self) -> UsZipGeoIndex | None:
        if not self._zip_geo_loaded:
            self._zip_geo_cache = UsZipGeoIndex.from_snapshot_dir(self.snapshot_dir)
            self._zip_geo_loaded = True
        return self._zip_geo_cache

    def _verify_manifest(self) -> None:
        expected_files: dict[str, dict[str, Any]] = self.manifest.get("files", {})
        fuel_filename = str(self.manifest.get("fuel_file", "eia_fuel_2026_11_30.json"))
        required_files = [
            (fuel_filename if rel == "eia_fuel_2026_11_30.json" else rel)
            for rel in SNAPSHOT_DATA_FILES
        ]
        for rel in required_files:
            if rel not in expected_files:
                raise SnapshotIntegrityError(
                    f"Required snapshot dataset {rel!r} missing from manifest.json"
                )
        for rel, meta in expected_files.items():
            target = self.snapshot_dir / rel
            if not target.exists():
                raise SnapshotIntegrityError(f"Missing snapshot file: {target}")
            actual = sha256_file(target)
            if actual != meta["sha256"]:
                raise SnapshotIntegrityError(
                    f"SHA-256 mismatch for {rel}: expected {meta['sha256']}, got {actual}"
                )

    def get_vehicle(self, vehicle_id: str) -> StandardAutomobile:
        """Return a StandardAutomobile from the EPA snapshot."""
        if vehicle_id not in self.vehicles:
            raise KeyError(f"Unknown standard vehicle_id: {vehicle_id}")
        return self.vehicles[vehicle_id]

    def list_vehicles(self) -> list[StandardAutomobile]:
        """Return all snapshot vehicles."""
        return list(self.vehicles.values())

    def get_tax_year_params(self, tax_year: int) -> dict[str, Any]:
        """Return IRS limits and mileage periods for a given tax year."""
        years = self.irs_params["tax_years"]
        key = tax_year if tax_year in years else str(tax_year)
        if key not in years:
            raise KeyError(f"Unsupported tax year in snapshot: {tax_year}")
        return years[key]

    def get_max_standard_auto_cost(self, tax_year: int) -> Decimal:
        """Return IRS maximum standard automobile cost for the tax year."""
        return Decimal(str(self.get_tax_year_params(tax_year)["max_standard_auto_cost"]))

    def get_safe_harbor_residual_pct(self, retention_years: int) -> Decimal | None:
        """Return IRS Rev. Proc. 2019-46 §6.02(7) safe harbor residual if defined."""
        table = self.irs_params["safe_harbor_residual_pct"]
        val = table.get(retention_years) or table.get(str(retention_years))
        return Decimal(str(val)) if val is not None else None

    def get_irs_standard_mileage_rate(self, tax_year: int, trip_date: date) -> Decimal:
        """Return exact IRS business standard mileage rate effective on trip_date."""
        periods = self.get_tax_year_params(tax_year)["standard_mileage_periods"]
        for p in periods:
            start = date.fromisoformat(p["start"])
            end = date.fromisoformat(p["end"])
            if start <= trip_date <= end:
                return Decimal(str(p["rate"]))
        # Fallback to latest period if date falls outside calendar year
        return Decimal(str(periods[-1]["rate"]))

    def get_fuel_price(self, state: str, fuel_type: str = "gasoline") -> tuple[Decimal, str]:
        """Return (price, unit) for a state's driving territory using EIA data."""
        st = state.strip().upper()
        if fuel_type == "electric":
            elec = self.eia_fuel["electricity_usd_per_kwh"]
            if st == "NATIONAL":
                return Decimal(str(elec["national"])), "USD_per_kWh"
            by_state = elec.get("by_state", {})
            if st in by_state:
                return Decimal(str(by_state[st])), "USD_per_kWh"
            padd = self.eia_fuel["state_to_padd"].get(st)
            price = elec["by_padd"].get(padd, elec["national"])
            return Decimal(str(price)), "USD_per_kWh"

        if st == "NATIONAL":
            return Decimal(str(self.eia_fuel["national_regular"])), "USD_per_gal"
        monitored = self.eia_fuel["monitored_states_regular"]
        if st in monitored:
            return Decimal(str(monitored[st])), "USD_per_gal"
        padd = self.eia_fuel["state_to_padd"].get(st)
        if padd and padd in self.eia_fuel["padd_regular"]:
            return Decimal(str(self.eia_fuel["padd_regular"][padd])), "USD_per_gal"
        return Decimal(str(self.eia_fuel["national_regular"])), "USD_per_gal"

    def get_maintenance_rate(self, state: str, vehicle_class: str) -> Decimal:
        """Return localized maintenance & tires per-mile cost using BLS regional multiplier."""
        st = state.strip().upper()
        base = Decimal(str(self.bls_maintenance["base_per_mile_by_class"][vehicle_class]))
        if st == "NATIONAL":
            mult = Decimal(str(self.bls_maintenance["regional_labor_multipliers"]["national"]))
        else:
            region = self.bls_maintenance["state_to_census_region"].get(st, "national")
            mult = Decimal(str(self.bls_maintenance["regional_labor_multipliers"][region]))
        return base * mult

    def get_insurance_estimate_with_citations(
        self, city: str, state: str, vehicle_class: str, zip_code: str = ""
    ) -> tuple[Decimal, str, Decimal, list[str]]:
        """Return (annual_insurance_usd, granularity_label, uncertainty_pct, serff_citations)."""
        st = state.strip().upper()
        if self.ratebook_store is not None and zip_code.strip() and st != "NATIONAL":
            q_res = self.ratebook_store.lookup_zip(st, zip_code, vehicle_class)
            if q_res is not None:
                return (
                    q_res.annual_premium,
                    q_res.granularity,
                    q_res.uncertainty_pct,
                    q_res.serff_tracking_numbers,
                )

        if st == "NATIONAL":
            state_avg = Decimal(str(self.naic_insurance["national_average_expenditure"]))
        else:
            state_avg = Decimal(
                str(
                    self.naic_insurance["state_average_expenditure"].get(
                        st, self.naic_insurance["national_average_expenditure"]
                    )
                )
            )
        uplift = Decimal(str(self.naic_insurance["full_coverage_favr_uplift"]))
        class_mult = Decimal(str(self.naic_insurance["vehicle_class_multipliers"][vehicle_class]))

        metro_key = f"{city.strip()}, {st}"
        relativities = self.naic_insurance["metro_territory_relativities"]
        geo_citations: list[str] = []
        if metro_key in relativities:
            territory_mult = Decimal(str(relativities[metro_key]))
            granularity = "state_doi_territory_adjusted"
        elif st != "NATIONAL" and zip_code.strip() and self.zip_geo is not None:
            geo_est = self.zip_geo.estimate_zip_relativity(zip_code, state=st)
            if geo_est is not None:
                territory_mult, granularity, geo_meta = geo_est
                if geo_meta.get("cbsa_code"):
                    geo_citations.append(f"CBSA-{geo_meta['cbsa_code']} ({geo_meta['cbsa_title']})")
                else:
                    geo_citations.append(f"ZCTA-{geo_meta['resolved_zcta']}")
            else:
                territory_mult = Decimal("1.00")
                granularity = "naic_state_average"
        else:
            territory_mult = Decimal("1.00")
            granularity = "naic_state_average"

        uncertainty = Decimal(str(self.naic_insurance["uncertainty_bands"][granularity]))
        cpi_factor = Decimal("1.00")
        if self.apply_bls_insurance_cpi and st != "NATIONAL":
            cpi_info = self.naic_insurance.get("bls_cpi_auto_insurance", {})
            cpi_factor = Decimal(
                str(cpi_info.get("latest_factor") or cpi_info.get("factor_2023_to_oct_2026", "1.00"))
            )
            granularity = f"{granularity}_bls_cpi_2026"
        annual_insurance = state_avg * uplift * class_mult * territory_mult * cpi_factor
        return annual_insurance, granularity, uncertainty, geo_citations

    def get_zip_geo_info(self, zip_code: str, state: str = "") -> dict[str, Any] | None:
        """Return Census ZCTA + OMB CBSA + nearest ZCTA metadata for any 5-digit US ZIP."""
        if self.zip_geo is None:
            return None
        est = self.zip_geo.estimate_zip_relativity(zip_code, state=state)
        if est is None:
            return None
        rel, granularity, meta = est
        rate, tax_cit = self.get_local_sales_tax_rate(meta["state"], zip_code=zip_code, force_local=True)
        meta["granularity"] = granularity
        meta["estimated_compact_suv_relativity"] = str(rel)
        meta["local_sales_tax_rate"] = str(rate)
        meta["local_sales_tax_citation"] = tax_cit
        return meta

    def get_local_sales_tax_rate(
        self,
        state: str,
        zip_code: str = "",
        force_local: bool = False,
    ) -> tuple[Decimal, str]:
        """Return (combined_sales_tax_rate, citation), checking ZIP CSV and county FIPS overrides."""
        st = state.strip().upper()
        states_cfg = self.state_dmv_tax["states"]
        cfg = states_cfg.get(st, states_cfg["DEFAULT"])
        base_rate = Decimal(str(cfg["sales_tax_rate"]))
        base_cit = str(cfg["citation"])

        zc = zip_code.strip().zfill(5) if zip_code and zip_code.strip() else ""
        if zc and zc in self._zip_sales_tax_overrides:
            return self._zip_sales_tax_overrides[zc], f"ZIP {zc} local combined sales tax override"

        if (self.apply_local_sales_tax or force_local) and zc and self.zip_geo is not None:
            resolved = self.zip_geo.resolve_zip(zc, state=st)
            if resolved is not None:
                rec, _ = resolved
                cnty = self.county_sales_tax_overrides.get(rec.county_fips)
                if cnty is not None:
                    return Decimal(str(cnty["combined_rate"])), str(cnty["citation"])
        return base_rate, base_cit

    def get_bls_insurance_cpi_info(self) -> dict[str, str]:
        """Return BLS CUUR0000SETE auto insurance CPI metadata."""
        return dict(self.naic_insurance.get("bls_cpi_auto_insurance", {}))

    def get_insurance_estimate(
        self, city: str, state: str, vehicle_class: str, zip_code: str = ""
    ) -> tuple[Decimal, str, Decimal]:
        """Return (annual_insurance_usd, granularity_label, uncertainty_pct)."""
        prem, gran, unc, _ = self.get_insurance_estimate_with_citations(
            city, state, vehicle_class, zip_code
        )
        return prem, gran, unc

    def get_dmv_and_tax(
        self,
        state: str,
        vehicle_cost: Decimal,
        retention_years: int,
        zip_code: str = "",
    ) -> tuple[Decimal, Decimal, str]:
        """Return (annual_sales_tax, annual_reg_and_property_tax, citation)."""
        st = state.strip().upper()
        states_cfg = self.state_dmv_tax["states"]
        cfg = states_cfg.get(st, states_cfg["DEFAULT"])
        sales_tax_rate, tax_citation = self.get_local_sales_tax_rate(st, zip_code=zip_code)
        flat_reg = Decimal(str(cfg["annual_registration_flat"]))
        ad_valorem = Decimal(str(cfg["ad_valorem_rate"]))
        # Approximate average depreciated value over retention period ~ 75% of MSRP
        annual_sales_tax = (vehicle_cost * sales_tax_rate) / Decimal(retention_years)
        annual_reg_prop = flat_reg + (vehicle_cost * Decimal("0.75") * ad_valorem)
        return annual_sales_tax, annual_reg_prop, tax_citation

    def get_strict_indemnification_info(self, state: str) -> dict[str, Any] | None:
        """Return strict state expense indemnification metadata if applicable."""
        st = state.strip().upper()
        return self.state_dmv_tax.get("strict_indemnification_states", {}).get(st)


def decode_vin_nhtsa(vin: str, timeout_seconds: float = 5.0) -> dict[str, str] | None:
    """Optional live lookup against NHTSA vPIC API; returns None if offline or invalid."""
    cleaned = vin.strip().upper()
    if len(cleaned) != 17:
        return None
    url = f"https://vpic.nhtsa.dot.gov/api/vehicles/decodevinvalues/{cleaned}?format=json"
    try:
        resp = httpx.get(url, timeout=timeout_seconds)
        resp.raise_for_status()
        results = resp.json().get("Results", [])
        if not results:
            return None
        row = results[0]
        return {
            "make": str(row.get("Make", "")).strip(),
            "model": str(row.get("Model", "")).strip(),
            "model_year": str(row.get("ModelYear", "")).strip(),
            "body_class": str(row.get("BodyClass", "")).strip(),
        }
    except Exception:
        return None

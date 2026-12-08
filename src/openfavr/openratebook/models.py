"""Pydantic v2 models for OpenRatebook public SERFF and State DOI insurance ratings."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field


class FavrInsurancePersona(BaseModel):
    """Standardized FAVR actuarial driver & coverage profile for pure geographic comparison."""

    clean_record: bool = True
    age_band: str = "35_55"
    annual_miles: int = 15000
    liability_limits: str = "100/300/50"
    comp_deductible: int = 500
    coll_deductible: int = 500
    business_use_endorsement: bool = True


class CoverageBaseRates(BaseModel):
    """Statewide base rates split by individual auto coverage line."""

    bi: Decimal
    pd: Decimal
    coll: Decimal
    comp: Decimal
    um: Decimal


class TerritoryRelativities(BaseModel):
    """Coverage-specific geographic territory relativity multipliers."""

    territory_code: str
    bi: Decimal
    pd: Decimal
    coll: Decimal
    comp: Decimal
    um: Decimal


class WorkedExample(BaseModel):
    """Printed worked policy premium example inside a SERFF filing for exact-match verification."""

    zip_code: str
    vehicle_class: str
    expected_annual_premium: Decimal
    description: str = ""


class CompiledCarrierFiling(BaseModel):
    """Executable rating tables and provenance extracted from a SERFF rate manual or State DOI source."""

    filing_id: str
    state: str
    carrier: str
    serff_tracking_number: str
    effective_date: str
    source_type: Literal["serff_pdf", "state_doi_survey", "synthetic_serff_pdf_fixture"]
    source_sha256: str
    market_share_weight: Decimal
    persona: FavrInsurancePersona = Field(default_factory=FavrInsurancePersona)
    base_rates: CoverageBaseRates
    vehicle_class_symbols: dict[str, Decimal]
    zip_to_territory: dict[str, str]
    territory_relativities: dict[str, TerritoryRelativities]
    worked_examples: list[WorkedExample] = Field(default_factory=list)


class CarrierZipQuote(BaseModel):
    """Computed annual premium breakdown for one carrier and one ZIP code."""

    carrier: str
    serff_tracking_number: str
    territory_code: str
    bi: Decimal
    pd: Decimal
    coll: Decimal
    comp: Decimal
    um: Decimal
    annual_premium: Decimal
    market_share_weight: Decimal
    source_type: str = "serff_pdf"
    effective_date: str = ""


class ZipInsuranceLookupResult(BaseModel):
    """Market-share-weighted ZIP-level insurance estimate with SERFF or DOI survey citations."""

    state: str
    zip_code: str
    vehicle_class: str
    annual_premium: Decimal
    granularity: Literal[
        "serff_zip_filed",
        "serff_zcta_neighbor_fallback",
        "doi_survey_zip",
        "doi_survey_zcta_neighbor_fallback",
    ]
    uncertainty_pct: Decimal
    carrier_count: int
    serff_tracking_numbers: list[str]
    carrier_quotes: list[CarrierZipQuote]
    fallback_source_zips: list[str] = Field(default_factory=list)


class SpatialAnomaly(BaseModel):
    """Flagged geographic discontinuity (e.g., 10x OCR decimal-shift extraction error)."""

    zip_code: str
    state: str
    premium: Decimal
    neighbor_median: Decimal
    ratio: Decimal
    severity: Literal["ERROR", "WARNING"]


class SpatialValidationReport(BaseModel):
    """Statewide ZCTA continuity and coverage audit report."""

    state: str
    total_zips_checked: int
    exact_zip_count: int
    fallback_zip_count: int
    anomaly_count: int
    anomalies: list[SpatialAnomaly]
    passed: bool

"""OpenRatebook: Public-filing SERFF & State DOI ZIP-level auto insurance rating engine."""

from __future__ import annotations

from .models import (
    CarrierZipQuote,
    CompiledCarrierFiling,
    CoverageBaseRates,
    FavrInsurancePersona,
    SpatialAnomaly,
    SpatialValidationReport,
    TerritoryRelativities,
    WorkedExample,
    ZipInsuranceLookupResult,
)
from .serff_compiler import (
    compile_filing_from_pdf,
    generate_reference_serff_pdf,
    parse_cdi_survey_csv,
    rate_zip_for_filing,
    verify_filing_worked_examples,
)
from .carrier_parsers import (
    CARRIER_PARSERS_CATALOG,
    TOP_10_FLEET_STATES,
    compile_carrier_serff_pdf,
)
from .spatial import cross_check_against_doi_survey, validate_spatial_continuity
from .state_pipeline import (
    calibrate_openratebook_against_dec_pages,
    compile_state_serff_directory,
    populate_census_zcta_neighbors,
    verify_state_sources_md,
)
from .store import OpenRatebookStore

__all__ = [
    "CARRIER_PARSERS_CATALOG",
    "CarrierZipQuote",
    "CompiledCarrierFiling",
    "CoverageBaseRates",
    "FavrInsurancePersona",
    "OpenRatebookStore",
    "SpatialAnomaly",
    "SpatialValidationReport",
    "TOP_10_FLEET_STATES",
    "TerritoryRelativities",
    "WorkedExample",
    "ZipInsuranceLookupResult",
    "calibrate_openratebook_against_dec_pages",
    "compile_carrier_serff_pdf",
    "compile_filing_from_pdf",
    "compile_state_serff_directory",
    "cross_check_against_doi_survey",
    "generate_reference_serff_pdf",
    "parse_cdi_survey_csv",
    "populate_census_zcta_neighbors",
    "rate_zip_for_filing",
    "validate_spatial_continuity",
    "verify_filing_worked_examples",
    "verify_state_sources_md",
]

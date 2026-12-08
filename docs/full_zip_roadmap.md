# OpenFAVR Full U.S. ZIP Coverage — Architecture & Build Plan

OpenFAVR separates ZIP-level FAVR accuracy into **Path A** (100% U.S. Census/CBSA + local sales tax geographic backbone, shipped today) and **Path B** (nationwide Tier-1 SERFF carrier rate-manual parsers, staged by state fleet volume). See also the full post-`v0.2.0` [10x Ambitious Build Plan](build_plan.md) for upcoming **Judge 22** multi-state accuracy targets (`<= 5%` median APE) and Dec-Page closed-loop telemetry.

---

## Path A — 100% U.S. Census ZCTA + OMB CBSA + Sales Tax Backbone (Implemented)

Every valid 5-digit U.S. ZIP code (~41,700 USPS ZIPs mapped via 33,642 Census 2024 ZCTAs + 3-digit SCF prefix resolution) resolves deterministically across all 50 states + DC:

1. **Tier 1 (`serff_zip_filed`, ±4%):** OpenRatebook SQLite ZIP rates from compiled state SERFF manuals (CA 2,008 ZIPs calibrated to `r = 0.836`, `3.59%` median LOOCV error vs. 48-carrier CDI benchmark).
2. **Tier 2 (`doi_survey_zip` / `state_doi_survey`, ±8% / explicit metro `state_doi_territory_adjusted`, ±12%):** Imported State DOI CSV/PDF rate comparison tables across 21 explicit DOI adapters (CA, TX, FL, NY, IL, NJ, PA, OH, GA, NC, MI, VA, WA, AZ, MA, CO, MD, DC, TN, IN, MO) + all 50-state SERFF fallback, including **Census ZCTA county/borough/FIPS/CBSA expansion** (mapping county-level TX/FL/NY/IL surveys onto every ZCTA) and Top-50 U.S. metro territory relativities.
3. **Tier 3 (`cbsa_zip_adjusted`, ±14%):** Any other U.S. ZIP resolves via `UsZipGeoIndex` (`us_zip_cbsa_2024.csv.gz` + `cbsa_catalog_2024.json`) across **925 OMB CBSAs** (adjusting for Central vs. Outlying suburban counties and Non-CBSA rural areas), plus `cKDTree` Haversine nearest-ZCTA neighbor search (`GET /api/zip/{zip_code}`).
4. **Local Sales Tax & DMV:** Major county County-FIPS motor vehicle combined sales tax overrides (`county_sales_tax_overrides.json`) plus `local_sales_tax_csv` ingestion for custom 41,000-ZIP DOR/TaxJar tables.

---

## Path B — 50-State Tier-1 SERFF Carrier Rate Manual Pipeline (Build Plan)

Our California experiment (Outside Judge 7) demonstrated that compiling **just 3 top-market-share carriers per state** achieves ~`3.6%` median error against full 48-carrier regulatory benchmarks. Major national carriers (Progressive, GEICO, State Farm, Allstate/Travelers) reuse nearly identical rating-manual table structures across states.

### Phase B1 — Reusable Carrier-Family PDF Parsers (Top 10 Fleet States — Parser Pipeline Shipped)
- **Target Jurisdictions (~70% of U.S. FAVR drivers):** `TX`, `FL`, `NY`, `IL`, `NJ`, `PA`, `GA`, `OH`, `NC`, `WA`.
- **Implemented Tooling (`src/openfavr/openratebook/carrier_parsers.py` & `state_pipeline.py`):**
  1. Generalized multi-state SERFF PDF parsers supporting PIP/no-fault folding, ZIP range expansion filtered by real Census ZCTAs, and worked-example self-tests for:
     - **Progressive Group** (`parse_progressive_serff_pdf` — ZIP-direct coverage factors)
     - **GEICO Indemnity / General** (`parse_geico_serff_pdf` — territory relativity factors + ZIP range crosswalk)
     - **State Farm Mutual** (`parse_state_farm_serff_pdf` — territory dollar base rates normalized to median base × multipliers)
     - **Allstate / Travelers** (`parse_allstate_travelers_serff_pdf` — geographic tier/band factor matrix + ZIP assignments)
  2. Multi-state directory compiler (`openfavr ratebook build-state --state TX --raw-dir data/raw_filings/TX` and batch `openfavr ratebook build-multistate --raw-root data/raw_filings`), **Top-10 acquisition scaffold (`openfavr ratebook init-state --state <ST>`)**, and coverage auditing (`openfavr ratebook status`), with `SOURCES.md` SHA-256 verification, atomic staged temp-DB replacement, real Census `cKDTree` ZCTA neighbor insertion, spatial continuity checks, and State DOI survey cross-check (`Pearson r` & median APE%).
  3. **Operator Step (Public Record Acquisition):** Download ~3 approved public carrier SERFF manuals per state from SFA (`https://filingaccess.serff.com/sfa/home/<ST>`) into `data/raw_filings/<ST>/` (excluded from Git via `.gitignore`) with `SOURCES.md` SHA-256 checksums, then run `openfavr ratebook build-state`.

### Phase B2 — Remaining 39 States + DC & Semi-Annual Refresh
- Extend the 4 reusable carrier-family parsers across the remaining 39 states + DC.
- Maintain a public-records/FOIA template for the ~4–5 jurisdictions that require email/records requests rather than web SFA PDF downloads.
- Publish semi-annual compiled territory relativity snapshots synchronized with quarterly EIA fuel + BLS CPI refreshes (`openfavr refresh-data`).

### Phase B3 — Enterprise BYO Ratebook & Dec-Page Calibration Loop (Shipped)
- **Commercial Ratebook Connector:** Schema presets in `ingest_state_doi_csv` for enterprise-licensed ZIP actuarial tables.
- **Self-Calibrating Dec-Page Telemetry (`calibrate_openratebook_against_dec_pages`):** Compares anonymized driver Declarations Page annualized premiums inside the employer's local VPC against OpenRatebook predictions and flags any ZIP with `> 15%` under-pricing drift prior to monthly CA § 2802 / IL / MA closes.

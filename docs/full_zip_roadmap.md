# OpenFAVR Full U.S. ZIP Coverage — Architecture & Build Plan

OpenFAVR separates ZIP-level FAVR accuracy into **Path A** (100% U.S. Census/CBSA + local sales tax geographic backbone, shipped today) and **Path B** (nationwide Tier-1 SERFF carrier rate-manual parsers, staged by state fleet volume).

---

## Path A — 100% U.S. Census ZCTA + OMB CBSA + Sales Tax Backbone (Implemented)

Every valid 5-digit U.S. ZIP code (~41,700 USPS ZIPs mapped via 33,642 Census 2024 ZCTAs + 3-digit SCF prefix resolution) resolves deterministically across all 50 states + DC:

1. **Tier 1 (`serff_zip_filed`, ±4%):** OpenRatebook SQLite ZIP rates from compiled state SERFF manuals (CA 2,008 ZIPs calibrated to `r = 0.836`, `3.59%` median LOOCV error vs. 48-carrier CDI benchmark).
2. **Tier 2 (`state_doi_survey`, ±8% / explicit metro `state_doi_territory_adjusted`, ±12%):** Imported State DOI CSV/PDF rate comparison tables across 21 explicit DOI adapters (CA, TX, FL, NY, IL, NJ, PA, OH, GA, NC, MI, VA, WA, AZ, MA, CO, MD, DC, TN, IN, MO) + all 50-state SERFF fallback, and Top-50 U.S. metro territory relativities.
3. **Tier 3 (`cbsa_zip_adjusted`, ±14%):** Any other U.S. ZIP resolves via `UsZipGeoIndex` (`us_zip_cbsa_2024.csv.gz` + `cbsa_catalog_2024.json`) across **925 OMB CBSAs** (adjusting for Central vs. Outlying suburban counties and Non-CBSA rural areas), plus `cKDTree` Haversine nearest-ZCTA neighbor search (`GET /api/zip/{zip_code}`).
4. **Local Sales Tax & DMV:** Major county County-FIPS motor vehicle combined sales tax overrides (`county_sales_tax_overrides.json`) plus `local_sales_tax_csv` ingestion for custom 41,000-ZIP DOR/TaxJar tables.

---

## Path B — 50-State Tier-1 SERFF Carrier Rate Manual Pipeline (Build Plan)

Our California experiment (Outside Judge 7) demonstrated that compiling **just 3 top-market-share carriers per state** achieves ~`3.6%` median error against full 48-carrier regulatory benchmarks. Major national carriers (Progressive, GEICO, State Farm, Allstate/Travelers) reuse nearly identical rating-manual table structures across states.

### Phase B1 — Reusable Carrier-Family PDF Parsers (Top 10 Fleet States)
- **Target Jurisdictions (~70% of U.S. FAVR drivers):** `TX`, `FL`, `NY`, `IL`, `NJ`, `PA`, `GA`, `OH`, `NC`, `WA`.
- **Deliverables:**
  1. Generalized multi-state SERFF PDF parsers (`src/openfavr/openratebook/carrier_parsers/`) for:
     - **Progressive Group** (factor product: base × territory ZIP/tier × symbol/class)
     - **GEICO Indemnity / General** (territory group lookup + class relativity)
     - **State Farm Mutual** (county/ZIP zone base rate × symbol)
     - **Allstate / Travelers** (ZIP tier + factor product)
  2. Official **SERFF Filing Access (`https://filingaccess.serff.com`)** manual acquisition workflow per state (~3 top-share filings/state, SHA-256 sealed in `data/raw_filings/<ST>/SOURCES.md`, raw third-party PDFs excluded from Git).
  3. Cross-check LOOCV Outside Judges per state comparing 3-carrier composite rates against public state DOI surveys (HelpInsure TX, CHOICES FL, NY DFS, MD MIA, NJ DOBI), targeting **Pearson r >= 0.80** and **median APE <= 6%**.
  4. Compact compiled ZIP index distribution (`openratebook_<ST>.sqlite` or JSON index packs with signed `SOURCES.md` hashes).

### Phase B2 — Remaining 39 States + DC & Semi-Annual Refresh
- Extend the 4–6 reusable carrier-family parsers across the remaining 39 states + DC.
- Maintain a public-records/FOIA template for the ~4–5 jurisdictions that require email/records requests rather than web SFA PDF downloads.
- Publish semi-annual compiled territory relativity snapshots synchronized with quarterly EIA fuel + BLS CPI refreshes (`openfavr refresh-data`).

### Phase B3 — Enterprise BYO Ratebook & Dec-Page Calibration Loop
- **Commercial Ratebook Connector:** Schema presets in `ingest_state_doi_csv` for enterprise-licensed ZIP actuarial tables.
- **Self-Calibrating Dec-Page Telemetry:** Optional anonymized/aggregated comparison (within the employer's own database) of uploaded driver Declarations Page annualized premiums vs. OpenRatebook predictions to flag shifting carrier ZIP relativities prior to monthly CA § 2802 / IL / MA closes.

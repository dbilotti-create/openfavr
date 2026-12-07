# OpenRatebook Multi-State Public Auto Insurance Acquisition Guide

OpenFAVR strictly separates verified regulatory filings (`serff_zip_filed`, `state_doi_survey`) from coarse state averages (`naic_state_average`). Never scrape bot-gated portals or fabricate carrier filings.

## Supported State Adapters (`openfavr ratebook ingest-state-csv`)

| State | Agency & Source | Citation Tag | Download Instructions |
|---|---|---|---|
| **CA** | California Dept. of Insurance (CDI) 2522A Survey + SERFF WARFF | `DOI-SURVEY-CA` / SERFF IDs | Bundled real calibration in `data/raw_filings/CA/` (`openfavr ratebook build-ca-real`) |
| **TX** | Texas Dept. of Insurance (TDI HelpInsure) — https://www.helpinsure.com/auto.html | `TX-TDI-HELPINSURE` | Export rate comparison table CSV with `CompanyName`, `ZipCode`, `County`, `AnnualPremium` (or `SixMonthPremium`) |
| **FL** | Florida OIR CHOICES — https://floir.com/property-casualty/auto-insurance-rate-comparisons | `FL-OIR-CHOICES` | Export CHOICES CSV with `Insurer`, `ZIP`, `County`, `AnnualPremium` |
| **NY** | New York Dept. of Financial Services (DFS) — https://www.dfs.ny.gov/consumers/auto_insurance | `NY-DFS-GUIDE` | Export NY DFS regional/ZIP rate CSV with `Carrier`, `ZipCode`, `Region`, `AnnualPremium` |
| **IL** | Illinois Dept. of Insurance (IDOI) — https://idoi.illinois.gov/ | `IL-DOI-SERFF` | Export IDOI / SERFF table CSV with optional `SERFFTrackingNumber` column |

Example ingestion command:
```bash
openfavr ratebook ingest-state-csv --state TX --csv tx_helpinsure_2026.csv --db build/openratebook.sqlite
```

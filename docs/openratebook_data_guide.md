# OpenRatebook Multi-State Public Auto Insurance Acquisition Guide

OpenFAVR strictly separates verified regulatory filings (`serff_zip_filed`, `state_doi_survey`) from coarse state averages (`naic_state_average`). Never scrape bot-gated portals or fabricate carrier filings.

## Supported State Adapters (21 Explicit State DOIs + All 50 States SERFF Fallback)

Use `openfavr ratebook list-states` or `GET /api/ratebook/states` to view all registered adapters. Any valid 2-letter US state or DC code is accepted by `ingest-state-csv` and `ingest-state-pdf`.

| State | Agency & Source | Citation Tag | Notes |
|---|---|---|---|
| **CA** | California Dept. of Insurance (CDI) 2522A Survey + SERFF WARFF | `DOI-SURVEY-CA` | Bundled real CA SERFF parser (`openfavr ratebook build-ca-real`) |
| **TX** | Texas Dept. of Insurance (TDI HelpInsure) | `TX-TDI-HELPINSURE` | https://www.helpinsure.com/auto.html |
| **FL** | Florida OIR CHOICES | `FL-OIR-CHOICES` | https://floir.com/property-casualty/auto-insurance-rate-comparisons |
| **NY** | New York Dept. of Financial Services (DFS) | `NY-DFS-GUIDE` | https://www.dfs.ny.gov/consumers/auto_insurance |
| **IL** | Illinois Dept. of Insurance (IDOI) | `IL-DOI-SERFF` | https://idoi.illinois.gov/ |
| **NJ** | New Jersey DOBI | `NJ-DOBI-GUIDE` | https://www.nj.gov/dobi/division_consumers/insurance/auto.html |
| **PA** | Pennsylvania Insurance Dept. (PID) | `PA-PID-SERFF` | https://www.pa.gov/agencies/insurance.html |
| **OH** | Ohio Dept. of Insurance (ODI) | `OH-ODI-SERFF` | https://insurance.ohio.gov/ |
| **GA** | Georgia OCI | `GA-OCI-SERFF` | https://oci.georgia.gov/ |
| **NC** | North Carolina DOI / NCRB | `NC-DOI-RATEBUREAU` | https://www.ncdoi.gov/ |
| **MI** | Michigan DIFS | `MI-DIFS-SERFF` | https://www.michigan.gov/difs |
| **VA** | Virginia SCC Bureau of Insurance | `VA-SCC-GUIDE` | https://www.scc.virginia.gov/pages/Auto-Insurance |
| **WA** | Washington OIC | `WA-OIC-SERFF` | https://www.insurance.wa.gov/ |
| **AZ** | Arizona DIFI | `AZ-DIFI-SERFF` | https://difi.az.gov/ |
| **MA** | Massachusetts DOI | `MA-DOI-SERFF` | https://www.mass.gov/orgs/division-of-insurance |
| **CO** | Colorado DORA Division of Insurance | `CO-DORA-SERFF` | https://doi.colorado.gov/ |
| **MD** | Maryland Insurance Administration (MIA) | `MD-MIA-GUIDE` | https://insurance.maryland.gov/ |
| **DC** | DC DISB | `DC-DISB-GUIDE` | https://disb.dc.gov/ |
| **TN** | Tennessee TDCI | `TN-TDCI-SERFF` | https://www.tn.gov/commerce/insurance-division.html |
| **IN** | Indiana IDOI | `IN-IDOI-SERFF` | https://www.in.gov/idoi/ |
| **MO** | Missouri DCI | `MO-DCI-SERFF` | https://insurance.mo.gov/ |
| **All Other States** | State SERFF Public Access | `SERFF-FILING-<ST>` | Export CSV/PDF via `https://filingaccess.serff.com/sfa/home/<ST>` |

Example commands:
```bash
openfavr ratebook ingest-state-csv --state NJ --csv nj_dobi_2026.csv --db build/openratebook_multistate.sqlite
openfavr ratebook ingest-state-pdf --state MD --pdf md_mia_comparison_2026.pdf --db build/openratebook_multistate.sqlite
```

# OpenFAVR

An open-source, self-hosted **FAVR (Fixed and Variable Rate)** vehicle reimbursement platform for CFOs, Controllers, and Tax Teams — built with **FastAPI**, **Python Decimal precision**, and **SHA-256 pinned public data**.

Grounded directly in:
- **IRS Rev. Proc. 2019-46 Section 6** (FAVR safe-harbor rules, retention/residual schedules, 30-day § 6.06/§ 6.07 declarations, and non-compliance reclassification)
- **IRS Notice 2026-10 & Announcement 2026-11** (\$61,700 maximum standard automobile cost; 72.5¢/mi Jan–Jun 2026 and 76.0¢/mi Jul–Dec 2026 standard mileage rates)
- **IRC § 274(d) & Treas. Reg. § 1.62-2** (contemporaneous trip substantiation and 60-day Accountable Plan window)
- **California Labor Code § 2802 / PAGA & Strict Indemnification States** (self-healing monthly true-ups, P95 reserve modeling, and receipt escape-hatch workflows)

> **Legal & Tax Disclaimer:** OpenFAVR is open-source calculation and compliance software provided under the MIT License for informational and administrative tooling purposes. It does not constitute legal, tax, or accounting advice. Employers should have qualified tax and employment counsel review plan documents, insurance coverage requirements, and state-specific true-up policies before rollout.

---

## Key CFO & Operational Capabilities

- **60-Second CFO Shadow X-Ray (`/xray` & `openfavr xray run`):** Drop in your existing flat-allowance CSV or commercial FAVR vendor rate sheet to generate a **Board Switching Brief PDF**, **5-sheet Live-Formula Excel Model (`cfo_financial_model.xlsx`)**, CA § 2802 / PAGA exposure schedule, latent IRS disqualifier scan, and personalized employee transition letters.
- **Zero-CLI First-Run Setup Wizard (`/setup`) & Role-Gated Portal (`/portal`):** Browser cookie sessions (`HttpOnly`), interactive Driver Compliance Dossier (`/portal/drivers/{id}`), 1-click Close Preview dry-run, and RBAC team management (`admin`, `payroll`, `auditor`, `employee`).
- **Zero-Login Driver Ops (`/action/{token}` & Email-In):** Drivers upload insurance Dec Page PDFs via scoped capability URLs or forward MileIQ / Stride CSVs via email (processed automatically by the background worker via IMAP).
- **Optional Local Ollama & BYOK Vision OCR (`src/openfavr/vision_ocr.py`):** Configure `OPENFAVR_VISION_PROVIDER=ollama` (`llama3.2-vision` completely on-prem) or BYOK Gemini / OpenAI / Anthropic to OCR scanned Dec Pages and CA § 2802 receipts — while keeping 100% of rate, tax, and VIN check-digit validation in deterministic Python.
- **Shareable Fleet Policy Playbooks (`playbooks/`):** Ready-to-use YAML policies for CA § 2802 fleets, National Field Sales SUVs, Field Service Pickups, and EV Transition fleets, plus `irs_audit_response_checklist.md`.
- **Turnkey Docker Compose + Mailpit + Background Worker:** Runs web UI (`:8000`), scheduled worker (`openfavr worker`), Mailpit SMTP capture UI (`:8025`), S3/R2-compatible blob storage or AES-256-GCM local vault, and HMAC-SHA256 signed artifact URLs.
- **Payroll & ERP Exporters + DR Backups:** ADP, Gusto, Rippling, Generic GL, NetSuite CSV, QuickBooks Desktop `.iif`, Xero CSV, encrypted online SQLite backups (`openfavr deploy backup`), and 7-year IRS retention purge.

---

## Quickstart (100% Offline Reproducible)

Run the full test suite (all **19 Outside Judges**, **62 tests**):
```powershell
python -m pytest -v -s
```

Run the CLI against the included 10-driver multi-state demo fleet:
```powershell
$env:PYTHONPATH = "src"
python -m openfavr.cli playbooks list
python -m openfavr.cli build --config examples/demo_fleet/program.yaml --roster examples/demo_fleet/roster.csv --declarations examples/demo_fleet/declarations.json --logs examples/demo_fleet/mileage_logs.csv --out build/demo_audit_pack
python -m openfavr.cli xray run --csv examples/demo_fleet/roster.csv --out build/demo_xray
```

Launch the local Web UI (`http://127.0.0.1:8000`), Setup Wizard (`/setup`), and CFO X-Ray (`/xray`):
```powershell
$env:PYTHONPATH = "src"
python -m openfavr.cli serve --host 127.0.0.1 --port 8000
```

## One-Command Docker Self-Hosting

```bash
cp .env.example .env
openfavr deploy generate-pii-key   # paste into OPENFAVR_PII_KEY in .env
docker compose up --build -d       # launches FastAPI (:8000) + Worker + Mailpit (:8025)
```

Read [docs/build_plan.md](docs/build_plan.md), [docs/cfo_playbook.md](docs/cfo_playbook.md), [docs/deployment.md](docs/deployment.md), [docs/openratebook_data_guide.md](docs/openratebook_data_guide.md), and [docs/full_zip_roadmap.md](docs/full_zip_roadmap.md) for the `v0.3.0–v1.0.0` roadmap, production rollout, and full-US ZIP coverage guides.

---

## Public Data Provenance (`data/snapshots/2026-q4-r2/`)

Every snapshot file is SHA-256 verified by `SnapshotStore` at load time via `manifest.json`:

| Dataset | Source | Granularity & Honest Limitations |
|---|---|---|
| `irs_parameters.yaml` | IRS Rev. Proc. 2019-46, Notice 2025-05, Notice 2026-10, Announcement 2026-11 | Exact statutory limits, safe-harbor residuals (70%/60%/50%), and H1/H2 mileage rates |
| `eia_fuel_2026_11_30.json` | U.S. EIA Weekly Retail Gasoline Update + State Residential kWh tariffs | Monitored state prices (CA, NY, TX) + PADD regional averages + 51-state EV kWh rates |
| `epa_vehicles.json` | EPA / DOE FuelEconomy.gov | 24 standard vehicles (gasoline MPG / EV kWh-per-100mi) and 2026 MSRP |
| `bls_maintenance.json` | BLS CPI Motor Vehicle Maintenance & Repair + AAA YDC class baselines | Per-mile maintenance/tire baselines x BLS regional labor multipliers |
| `naic_insurance.json` | NAIC 2023 Auto Insurance Database + AAA full-coverage uplift + Top-50 metro relativities | Tiered provenance: OpenRatebook SERFF/DOI (`serff_zip_filed`), Top-50 metro (`state_doi_territory_adjusted`), Census CBSA ZIP (`cbsa_zip_adjusted`), and fallback (`naic_state_average`) |
| `us_zip_cbsa_2024.csv.gz` + `cbsa_catalog_2024.json` | U.S. Census Bureau 2024 ZCTA Gazetteer, 2020 ZCTA-County Relationship & 2023 OMB CBSAs | **33,642 ZCTAs across all 50 states + DC** and **925 CBSAs**, with 3-digit SCF PO-box fallback and Haversine `cKDTree` nearest-ZCTA neighbors |
| `state_dmv_tax.yaml` + `county_sales_tax_overrides.json` | State DMV / tax statutes + major county motor vehicle sales-tax schedules | Top states + county FIPS overrides (`apply_local_sales_tax=True`) + custom ZIP CSV support |
| `aaa_benchmarks_2025.json` | AAA *Your Driving Costs* | External benchmark target (raw total and FAVR-eligible total excluding loan interest) |

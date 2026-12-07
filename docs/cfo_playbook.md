# OpenFAVR 30-Day CFO Rollout Playbook

A practical four-week cutover guide for CFOs, Controllers, Tax Directors, and Employment Counsel moving from a taxable flat car allowance or commercial FAVR vendor (Motus / Cardata / mBurse) to self-hosted OpenFAVR.

---

## Week 1 — 60-Second Shadow X-Ray & Board Financial Model
1. Export your current payroll car-allowance file or incumbent vendor rate sheet to CSV (`employee_id, name, city, state, zip_code, hire_date, annual_miles, current_monthly_allowance`).
2. Run locally (zero PII leaves your network):
   ```bash
   openfavr xray run --csv current_fleet.csv --mode flat_allowance --out build/xray_cutover
   ```
   Or open `http://localhost:8000/xray` in your browser.
3. Inspect the generated artifacts in `build/xray_cutover/`:
   - `cfo_financial_model.xlsx`: 5-tab live-formula Excel workbook (`Executive Summary`, `4-Way Comparison`, `Driver Schedule`, `CA 2802 Reserve`, `Assumptions` with yellow sensitivity inputs).
   - `board_switching_brief.pdf`: 1-page executive switching memo highlighting employer savings, employee take-home gain, CA Labor Code § 2802 / PAGA under-reimbursement flags, and latent IRS Rev. Proc. 2019-46 risks.

## Week 2 — Pre-Launch CPA & Counsel Sign-Off + Playbook Selection
1. Pick a pre-built playbook in `playbooks/` (`ca_strict_2802_fleet.yaml`, `national_field_sales_suv.yaml`, `field_service_pickup.yaml`, or `ev_transition_fleet.yaml`) via `openfavr playbooks list` or in `/setup`.
2. Ingest any custom state DOI / SERFF insurance filings into OpenRatebook (`openfavr ratebook ingest-state-csv`).
3. Generate the CPA Sign-Off Binder:
   ```bash
   openfavr signoff-pack --config build/xray_cutover/program.yaml --roster build/xray_cutover/roster.csv --out build/signoff_pack
   ```
4. Share `cpa_prelaunch_signoff_binder.pdf` and `playbooks/irs_audit_response_checklist.md` with outside tax counsel and payroll.

## Week 3 — Self-Hosted Launch & Zero-Friction Driver Onboarding
1. Generate a 256-bit AES-GCM PII encryption key (`openfavr deploy generate-pii-key`), configure `.env`, and run `docker compose up --build -d`.
2. Complete the First-Run Setup Wizard at `/setup` (creates CFO Admin cookie session and imports roster).
3. Send personalized Employee Transition Letters (`employee_transition_letters/*.pdf`) and issue 1-tap signed action links (`POST /api/portal/admin/action-links`) so drivers upload their insurance Dec Page PDF at `/action/{token}` or forward MileIQ CSV exports to the inbound email alias.
4. Optionally enable `OPENFAVR_VISION_PROVIDER=ollama` (100% local `llama3.2-vision`) to OCR image-only scanned Dec Pages and CA § 2802 receipts directly into the admin review queue.

## Week 4 — Automated Clocks, Monthly Close & ERP Integration
1. Confirm `openfavr-worker` is running daily 30-day § 6.06 and 60-day § 274(d) clock sweeps and SMTP / Slack alerts.
2. Map ERP account codes (`GlAccountMapping`) and run **Close Preview** + **Monthly Close** (`POST /api/portal/admin/close-month`), which auto-computes CA § 2802 self-healing true-ups and § 6.07 excess taxable wages.
3. Download signed payroll & accounting files (`payroll_adp.csv`, `payroll_gusto.csv`, `payroll_rippling.csv`, `netsuite_journal.csv`, `quickbooks_desktop.iif`, `xero_journal.csv`).
4. Schedule verified encrypted backups (`openfavr deploy backup`) honoring the 7-year IRS statutory retention floor (`openfavr deploy retention-purge`).

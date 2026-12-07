# IRS Rev. Proc. 2019-46 & IRC § 274(d) Audit Response Checklist

Map IRS Information Document Requests (IDRs) and external CPA audit requests directly to deterministic OpenFAVR artifacts.

## 1. Standard Automobile & Cost Cap (§ 6.02 / IRS Notice 2026-10)
- **Statutory Limit:** Standard automobile cost must not exceed **$61,700** for 2026.
- **OpenFAVR Artifact:** `cpa_prelaunch_signoff_binder.pdf` + `signoff_checklist.json` + SHA-256 `data/snapshots/2026-q4/manifest.json`.
- **Verification:** Confirm `standard_auto_cost <= max_standard_auto_cost` and non-control/non-luxury vehicle selection.

## 2. Employee Coverage & Control Employee Tests (§ 6.05)
- **Statutory Rules:** At least **5 covered employees** during the calendar year; **< 50% management**; zero control employees / officers (>1% owner or officer above Rev. Proc. threshold).
- **OpenFAVR Artifact:** `compliance_report.json` (`openfavr build` / Audit Pack) and `audit_events` table in SQLite/PostgreSQL.

## 3. Initial & Annual § 6.06 Substantiation (Within 30 Days)
- **Statutory Rule:** Driver must submit VIN, vehicle purchase/cap cost (>= 90% of standard auto MSRP), current odometer, proof of required liability/comp/coll limits, and no-prohibited-depreciation attestation within **30 days** of enrollment or change.
- **OpenFAVR Artifact:** Driver Dossier PDF (`GET /api/portal/admin/driver/{id}/dossier.pdf`), ISO-3779 VIN check-digit validation record, SHA-256 stored insurance Dec Page PDF, and timestamped e-signature hash.

## 4. Contemporaneous IRC § 274(d) Mileage Logs & 60-Day Accountable Plan Window
- **Statutory Rules:** Every reimbursed trip records date, origin, destination, business purpose, and miles submitted within 60 days (Treas. Reg. § 1.62-2); at least 5,000 annual business miles or 80% of standard schedule.
- **OpenFAVR Artifact:** `mileage_validation.json`, per-period payroll variance schedules, and 60-day clock enforcement logs.

## 5. Annual Payroll Reconciliation & Form W-2 Box 1/3/5 Testing (§ 6.07)
- **Statutory Rule:** Excess payments above computed localized FAVR entitlement (or periods missing substantiation) must be reclassified as taxable wages subject to FICA & withholding.
- **OpenFAVR Artifact:** `period_reconciliations.csv`, `payroll_adp.csv` / `payroll_gusto.csv` / `payroll_rippling.csv`, and `gl_journal.csv`.

## 6. Strict-State Expense Indemnification Defense (CA Labor Code § 2802 / IL / MA)
- **OpenFAVR Artifact:** Monthly `ca_2802_trueup` adjustment rows, reviewed driver maintenance/tire receipts, and CFO P95 true-up reserve modeling in `cfo_financial_model.xlsx`.

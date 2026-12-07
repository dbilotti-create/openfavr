# Changelog

## 0.1.0 (2026-12-07)
- **Core Compliance Engine (Judges 1–3):** IRS Rev. Proc. 2019-46 § 6 FAVR engine, IRC § 274(d) & Treas. Reg. § 1.62-2 60-day mileage auditor, CA Labor Code § 2802 / strict-state P95 simulator, 4-way CFO comparator, deterministic Audit Pack.
- **OpenRatebook ZIP Insurance (Judges 4–7):** SERFF PDF & State DOI CSV compiler, real California 2026 SERFF + CDI survey calibration (2,008 real CA ZIPs, 3.59% LOOCV median APE), TX/FL/NY/IL DOI adapters.
- **Rung 1 Live-Ops & Payroll Close (Judge 8):** 50-state+DC DMV & BLS CPI `CUUR0000SETE`, append-only SQLite monthly close ledger, Gusto/ADP/Rippling/balanced GL/W-2 Box 12L exporters, PyMuPDF PDFs.
- **Rung 2 Portal & Clocks (Judge 9):** RBAC + scrypt + magic links, hash-chained `audit_events`, PyMuPDF dec-page parser + ISO-3779 VIN validator, automated 30/60-day compliance clocks.
- **Rung 3 Enterprise Controls (Judge 10):** AES-256-GCM PII vault & key rotation, automated EIA/BLS quarterly snapshot refresh (`openfavr refresh-data`), CPA Pre-Launch Sign-Off Binder PDF, Docker Compose self-hosting (`/health`, `/ready`).
- **Move 37 + Move 2 + Phase 4 Security (Judge 11):** 60-second CFO Shadow X-Ray (`openfavr xray`, `/xray`), zero-login driver upload links (`/action/{token}`), RFC-5322 email-in ingestion, self-healing CA § 2802 monthly floor, `OPENFAVR_PRODUCTION=1` lock-downs, live SMTP/Slack dispatchers.
- **Phases 5–7 Enterprise Completion (Judges 12–14):** Human-review queue & OCR callback hook, HR lifecycle & single-trip APIs, RBAC export artifact downloads, Cost-Center GL + QBO/NetSuite/Xero ERP exporters, append-only prior-period adjustments, multi-profile closes, year-end W-2/§ 6.07 rollover, 24-vehicle / 51-state EV snapshot expansion, WAL/Postgres helpers, encrypted backups, and 7-year IRS retention purge.

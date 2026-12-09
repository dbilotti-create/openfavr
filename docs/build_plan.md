# OpenFAVR 10x Ambitious Build Plan (`v0.3.0` → `v1.0.0`)

**Baseline:** OpenFAVR `v0.2.0` (`e816e12`, **62 tests passing**, Judges 1–19, 38/38 release-readiness findings resolved, green Compose + encrypted backup/restore CI).

**Goal Beyond the Goal:** Turn OpenFAVR from a self-hosted monthly FAVR calculator and portal into an **autonomous, zero-touch, cryptographically self-proving vehicle reimbursement rail** that eliminates manual monthly payroll rituals and survives an IRS Rev. Proc. 2019-46 or California §2802 / PAGA challenge in under 60 seconds.

---

## 1. Altitude — Three-Rung Evolution Ladder

OpenFAVR moves up three concrete operational rungs—from **replacing manual entry** → **replacing monthly close rituals** → **replacing trust in mutable databases**:

| Rung & Target Release | Core Transformation | What Stops Happening Manually |
|---|---|---|
| **Rung 1 (`v0.3.0` + `v0.3.1` — Shipped)**<br>Zero-Touch Data Plane | Live **PostgreSQL** parity (`DATABASE_URL` migrations + dual-engine ledger/auth), **NHTSA vPIC VIN decoding**, **HRIS/Payroll bidirectional connectors** (Gusto, Rippling, ADP, BambooHR dry-run diff + idempotent upsert), plus all 18 `v0.2.0` Codex review fixes (`#1–#18`). | No manual roster CSV re-uploads, no manual make/model/year/MSRP typing on §6.06, and `< 15 seconds/month` driver friction. |
| **Rung 2 (`v0.4.0` — Shipped)**<br>Autonomous Exception-Only Close & Driver PWA | Continuous **T-5d pre-close dry-run engine**: auto-nudges only drivers missing Dec Pages or 60-day trips, runs Vision OCR + VIN verification + **Zero-Install Driver PWA** (`/action/{token}`, VIN decode auto-fill, 1-tap trips), runs **closed-loop strict-state empirical Dec-Page drift alerts** (`> 10%`), gates closes on exceptions, and ties out post-paycheck net deltas automatically (`0004_v040_autonomous_close`). | Replaces the repetitive monthly close ritual with exception-only approval gates and auto-reconciled paychecks. |
| **Rung 3 (`v1.0.0` — Shipped)**<br>Self-Proving Audit & Litigation Immunity | Daily external **RFC 3161 Trusted Timestamping (TSA) Merkle anchors** (`merkle_tsa.py`, `0005_v100_merkle_tsa_anchors`) over `audit_events` + sealed closes, plus a standalone zero-DB **offline verifier (`openfavr verify-bundle`)** that cryptographically replays every calculation, rate snapshot, Dec Page hash, and W-2 tie-out independently without server access (**Judge 24**). | Opposing counsel or an IRS revenue agent can verify math, timestamps, and tamper-freedom independently without server access. |

---

## 2. Depth — Expert Methods & Hard Quantitative Targets

Rather than adding features superficially, each engineering pillar adopts the exact instruments used by top specialists in that field and sets pass/fail hard targets:

1. **P&C Actuarial Multi-State Compilation (`TX`, `FL`, `NY`, `IL`, `NJ`, `PA`, `GA`, `OH`, `NC`, `WA`):**
   - **Raw Material:** Approved Tier-1 SERFF rate/rule filings (`Progressive`, `GEICO`, `State Farm`, `Allstate/Travelers`) plus State DOI benchmark surveys (e.g., TDI HelpInsure, FLOIR CHOICES, NY DFS, IDOI) expanded via Census ZCTA/county/CBSA tables.
   - **Instruments:** Pip/no-fault coverage folding (`FL $10k`, `NY $50k`, `NJ $15k+`), strict **nested per-fold `scipy` LOOCV** (held-out ZIP targets isolated from both carrier and composite scaling), `cKDTree` spatial continuity checks, and worked-example assertions.
   - **Hard Target:** Coverage of **>= 70% of U.S. FAVR headcount** (Top-10 fleet states) with held-out DOI cross-check **`median APE <= 5.0%`**, **`Pearson r >= 0.85`**, and **0 spatial anomalies**.
2. **Multi-Year IRS §6.05(5) / §6.07 VIN Lifecycle & Basis Ledger:**
   - **Raw Material:** Multi-year effective-dated employee histories, `cost_as_new`, `first_allowance_year`, `first_year_standard_auto_cost`, cumulative FAVR depreciation paid, mid-year vehicle swaps, and annual cost-cap transitions (`2025 → 2026 → 2027`).
   - **Instruments:** Property-based **`hypothesis` multi-year statutory fuzzer** driving **100,000+ randomized 36-month fleet histories** against an independent clean-room Rev. Proc. 2019-46 oracle.
   - **Hard Target:** **0 false tax-free classifications**, exact §6.07 periodic depreciation schedules matching W-2 Box 1/3/5 and conditional Box 12 Code L to **`$0.00` penny drift**.
3. **Closed-Loop Strict-State Empirical Drift Engine:**
   - **Raw Material:** Driver-uploaded Declarations Pages, §2802 expense receipts, and EIA/BLS refresh streams.
   - **Instruments:** Anonymized telemetry regression comparing `annualized_dec_page_premium` vs. `OpenRatebook` ZIP predictions with **automated `> 10%` under-pricing alerts** before PAGA/statutory exposure accrues, backed by timestamped escape-hatch evidence.
   - **Hard Target:** Detect and auto-true-up strict-state territory spikes within **1 monthly close cycle** and eliminate unhedged §2802 shortfalls cleanly within approved policy reserve budgets.
4. **Dual-Engine Production ACID Parity:**
   - **Instruments:** Versioned **Alembic** migrations + **PostgreSQL** transactional `AuthStore`/`FavrLedger` + live Postgres CI service container + encrypted S3/R2 snapshot restore drills.
   - **Hard Target:** Exact byte/penny parity (`$0.00` drift) between SQLite WAL and PostgreSQL across 50-driver 12-month Judge 8 replays and cold failover restores.

---

## 3. Range — Cross-Disciplinary Crew & Instruments

Reframing OpenFAVR from *"vehicle reimbursement software"* to *"producing irrefutable tax, labor, and accounting proof with near-zero human labor"* brings five distinct specialist disciplines and their real tools into the build:

| Discipline | Concrete Operational Job | Specialist Method / Instrument |
|---|---|---|
| **P&C Pricing Actuary** | Eliminate coarse state averages across top fleet metros | `scipy` nested LOOCV, worked-example SERFF PDF harnesses, Census `cKDTree` spatial continuity verification |
| **IRS Tax Controversy CPA** | Guarantee Rev. Proc. 2019-46 & W-2 Box 12 Code L defensibility across multi-year vehicle rollovers | Clean-room statutory oracle + `hypothesis` 100k-history property-based fuzzer |
| **CA Wage-and-Hour / PAGA Defense Counsel** | Defuse strict-state §2802 class/PAGA liability proactively | Empirical Dec-Page drift detectors, timestamped escape-hatch claim workflows, discoverable defense binders |
| **Applied Cryptographer / Forensics Engineer** | Make post-close history and audit logs provably immutable outside the server | Merkle tree log commitments, external **RFC 3161 TSA** timestamps, KMS envelope encryption, standalone offline `openfavr verify-bundle` |
| **Field-Ops / Mobile UX Designer** | Compress monthly driver compliance from email attachments to seconds | Zero-install capability-scoped Driver PWA + real-time **NHTSA vPIC** VIN auto-fill |

---

## 4. Outside Judges & Hard Pass Criteria (`Judges 20–24`)

Every milestone ships with an automated Outside Judge grading the work without self-attestation:

- **Judge 20 (`v0.3.0` — Shipped):** Dual-Engine Postgres & Schema Migration Parity (`0001`–`0002` Alembic roundtrip + 12-month 50-driver Judge 8 replay on SQLite WAL vs. live `postgres:16`, `$0.00` W-2 drift).
- **Judge 21 (`v0.3.0` — Shipped):** NHTSA vPIC & HRIS Webhook Sync Idempotency (`>= 25` live golden VIN decodes cross-checked vs `epa_vehicles.json` + out-of-order/3x-duplicate HRIS webhooks yielding `$0.00` payroll drift).
- **Judge 22 (`v0.4.0`):** Top-10 State Real SERFF Benchmarks — compiles public SERFF carrier filings across target Tier-1 states and evaluates held-out nested LOOCV against independent State DOI surveys; passes only at `median APE <= 5.0%` and `Pearson r >= 0.85`.
- **Judge 23 (`v0.3.0` — Shipped):** 100k-History Multi-Year Statutory Fuzzer — Hypothesis property tests + 100,000 randomized 36-month trajectories (`2025 → 2026 → 2027` mid-retention swaps, basis rollovers, 1-day headcount gaps, pre-December separations) verified against clean-room oracle with `0` mismatches.
- **Judge 24 (`v1.0.0` — Shipped):** Zero-DB Offline Verifier & Adversarial Tamper Lab — independently checks RFC 3161 TSA Merkle proofs and sealed export bundles (`openfavr verify-bundle`), asserting 100% pass on valid bundles and 100% detection across 7 adversarial bit-flip/tamper attacks (PDFs, CSVs, W-2 `$0.01` cheat, audit rows, Merkle siblings, TSA signature, rogue cert swap).

---

## 5. Access & Prerequisites Matrix

| Dependency / Access | Status Today | What It Unlocks Next |
|---|---|---|
| Python 3.12, `pymupdf`, `scipy`, `cryptography`, `hypothesis`, `sqlalchemy`, `alembic`, `psycopg[binary]` | **Available** | Core engine, LOOCV calibration, dual-engine Postgres, PDF/XLSX rendering, 100k Hypothesis fuzzing |
| US Census 2024 ZCTA/CBSA index + `2026-q4-r2` 10-file snapshot | **Available** | Full 50-state+DC ZIP/county/CBSA resolution and DMV/tax lookups |
| Docker Compose + Mailpit + Caddyfile CI pipeline | **Available** | Automated stack, email-in/invite, and encrypted restore CI gates |
| **Live PostgreSQL service container** in CI (`postgres:16`) | **Available (`v0.3.0`)** | Judge 20 dual-engine ACID parity & Alembic CI verification |
| **NHTSA vPIC public API & 25-VIN fixture cache** (`vpic.nhtsa.dot.gov`) | **Available (`v0.3.0`)** | Zero-key VIN auto-decode confirming §6.05(5) vehicle year/make/model/fuel |
| **Real carrier SERFF manuals** for `TX`, `FL`, `NY`, `IL`, etc. (`data/raw_filings/<ST>`) | **Missing (Public SFA Pull)** | Judge 22 Tier-1 `serff_zip_filed` precision across Top-10 states (`<= 5%` APE) |
| **Sandbox HRIS / Payroll API credentials** (Gusto/Rippling/ADP) | **Missing (External)** | Live API push & post-paycheck automated reconciliation |
| **External RFC 3161 TSA endpoint** (e.g., FreeTSA / DigiCert) | **Missing (External)** | Independently verifiable third-party Merkle timestamp proofs (Judge 24) |

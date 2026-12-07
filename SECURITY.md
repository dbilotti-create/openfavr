# Security Policy

## Architecture & Data Protection
- **Encryption at Rest:** Setting `OPENFAVR_PII_KEY` (256-bit AES-GCM via `openfavr deploy generate-pii-key`) encrypts employee JSON records, vehicle declarations (VIN/cap cost), mileage trips, and uploaded insurance declarations PDFs inside SQLite (`enc:v1:<key_id>:...`), while replacing raw ledger `employee_name` fields with `[ENC:<id>]` tokens.
- **Production Lock-Down (`OPENFAVR_PRODUCTION=1`):** Hides raw magic-link tokens from HTTP responses, sends links exclusively over configured SMTP, disables caller-supplied filesystem `db_path`/`output_dir`/`export_dir` overrides (`HTTP 403`), attaches browser security headers (`CSP`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`), and rate-limits authentication endpoints (`HTTP 429`).
- **Tamper-Evident Audit Chain:** Every state mutation appends a SHA-256 hash-linked entry to `audit_events` (`verify_audit_chain()`).

## Reporting a Vulnerability
Please do not open public GitHub issues for sensitive security bugs. Report privately to your deployment security maintainer with reproduction details and affected version.

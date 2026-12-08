# OpenFAVR Self-Hosting & Production Deployment Guide

## 1. Local & Evaluation Stack (`docker compose up`)
The default [docker-compose.yml](../docker-compose.yml) launches three containers with zero external cloud dependencies:
- `openfavr` (`http://localhost:8000`): Web UI (`/setup`, `/login`, `/portal`, `/xray`, `/action/{token}`) + REST API
- `openfavr-worker`: Scheduled daily/hourly 30/60-day IRS compliance clocks & IMAP mileage email ingestion
- `mailpit` (`http://localhost:8025`): Local SMTP capture inbox so you can test magic links, team invites, and 1-tap driver upload emails immediately

Steps:
1. Copy `.env.example` to `.env`.
2. Generate `OPENFAVR_PII_KEY` (`openfavr deploy generate-pii-key`) and `OPENFAVR_DOWNLOAD_SECRET` (`python -c "import secrets; print(secrets.token_urlsafe(32))"`).
3. Run `docker compose up --build -d`.
4. Open `http://localhost:8000/setup` in your browser to create the initial CFO Admin account (`openfavr serve` or `openfavr web` for wheel/local launches).

## 2. Production TLS Deployment (`docker-compose.prod.yml`)
1. Copy `.env.prod.example` to `.env`, set `OPENFAVR_DOMAIN`, `OPENFAVR_ADMIN_EMAIL`, `OPENFAVR_PII_KEY` (`openfavr deploy generate-pii-key`), `OPENFAVR_DOWNLOAD_SECRET`, `OPENFAVR_SMTP_*` (`OPENFAVR_SMTP_USE_TLS=true`), and optional `OPENFAVR_S3_*`.
2. Ensure `/data/state` persists both `/data/state/openfavr_portal.sqlite` and `OPENFAVR_EXPORT_DIR=/data/state/exports` (active snapshot: `2026-q4-r2`).
3. Validate the Caddyfile and launch Caddy automatic HTTPS:
   ```bash
   docker compose -f docker-compose.prod.yml config --quiet
   docker compose -f docker-compose.prod.yml up --build -d
   ```
4. Run regular encrypted backup & fresh-volume restore verification drills:
   ```bash
   docker compose -f docker-compose.prod.yml exec openfavr openfavr deploy backup --db /data/state/openfavr_portal.sqlite --out /data/state/backups
   docker compose -f docker-compose.prod.yml exec openfavr openfavr deploy restore --backup-dir /data/state/backups --target-db /data/state/restored_verify.sqlite
   ```
5. Generate an auditor-ready Release Acceptance #2 payroll reconciliation sign-off binder:
   ```bash
   openfavr deploy acceptance-report --out build/acceptance_report
   ```

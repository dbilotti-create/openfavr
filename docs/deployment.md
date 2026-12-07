# OpenFAVR Self-Hosting & Production Deployment Guide

## 1. Local & Evaluation Stack (`docker compose up`)
The default [docker-compose.yml](../docker-compose.yml) launches three containers with zero external cloud dependencies:
- `openfavr` (`http://localhost:8000`): Web UI (`/setup`, `/login`, `/portal`, `/xray`, `/action/{token}`) + REST API
- `openfavr-worker`: Scheduled daily/hourly 30/60-day IRS compliance clocks & IMAP mileage email ingestion
- `mailpit` (`http://localhost:8025`): Local SMTP capture inbox so you can test magic links, team invites, and 1-tap driver upload emails immediately

Steps:
1. Copy `.env.example` to `.env`.
2. Generate `OPENFAVR_PII_KEY` via `openfavr deploy generate-pii-key`.
3. Run `docker compose up --build -d`.
4. Open `http://localhost:8000/setup` in your browser to create the initial CFO Admin account (zero CLI needed).

## 2. Production TLS Deployment (`docker-compose.prod.yml`)
1. Point your DNS A-record (`OPENFAVR_DOMAIN=favr.yourcompany.com`) to the host.
2. Set `OPENFAVR_PII_KEY`, `OPENFAVR_DOWNLOAD_SECRET`, `OPENFAVR_SMTP_*`, and optional `OPENFAVR_S3_*` in `.env`.
3. Launch with Caddy automatic HTTPS:
   ```bash
   docker compose -f docker-compose.prod.yml up --build -d
   ```
4. Back up encrypted SQLite state daily via:
   ```bash
   docker compose -f docker-compose.prod.yml exec openfavr openfavr deploy backup --db /data/state/openfavr_portal.sqlite --out /data/state/backups
   ```

# OpenFAVR Troubleshooting

## 1. `/portal` Redirects to `/setup`
- Expected on a brand-new database with zero active `admin` accounts. Complete the 60-second setup wizard at `/setup` or run `openfavr portal bootstrap-admin`.

## 2. Signed Document / Dossier Preview Fails with `401`
- Signed download links expire after 10 minutes (`ttl_seconds=600`) and use `OPENFAVR_DOWNLOAD_SECRET`. Reload the Employee Dossier page to mint a fresh signature, and ensure `OPENFAVR_DOWNLOAD_SECRET` is identical across container restarts.

## 3. Production Security Error (`HTTP 403`: Custom `db_path` disabled)
- When `OPENFAVR_PRODUCTION=1`, callers cannot override server file paths (`db_path`, `output_dir`, `export_dir`). Unset `db_path` in client requests so the server uses `OPENFAVR_PORTAL_DB`.

## 4. Port Conflicts (`8000`, `8025`, `1025`)
- Edit the host-side port mappings in `docker-compose.yml` (e.g., `"8080:8000"`) if another local service occupies `8000` or `8025`.

## 5. `PiiDecryptionError` on Startup
- `OPENFAVR_PII_KEY` does not match the key used when rows were encrypted. Restore the original key or rotate via `FavrLedger.rotate_pii_key(new_vault_with_fallback)`.

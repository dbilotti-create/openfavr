"""Consistent SQLite backups, encrypted restore verification, and 7-year IRS retention purge."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from .auth import AuthStore
from .crypto import PiiVault
from .db import open_sqlite_connection
from .ledger import FavrLedger
from .models import MileageTrip, VehicleDeclaration


def _check_sqlite_integrity(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
    finally:
        conn.close()
    if row is None or str(row[0]).lower() != "ok":
        raise RuntimeError(f"SQLite PRAGMA integrity_check failed for {db_path}: {row}")


def create_verified_backup(
    db_path: Path | str,
    output_dir: Path | str,
    pii_vault: PiiVault | None = None,
) -> dict[str, Any]:
    """Create a consistent SQLite backup (optionally AES-256-GCM encrypted) with SHA-256 manifest."""
    src = Path(db_path)
    if not src.exists():
        raise FileNotFoundError(f"Source database does not exist: {src}")

    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    staging_db = out / "openfavr_backup_plain.sqlite"
    src_conn = open_sqlite_connection(src)
    dst_conn = sqlite3.connect(str(staging_db))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()

    _check_sqlite_integrity(staging_db)
    chain_ok, event_count = AuthStore(staging_db).verify_audit_chain()
    if not chain_ok:
        staging_db.unlink(missing_ok=True)
        raise RuntimeError(f"Cannot seal backup: audit chain verification failed at event {event_count}")

    plain_bytes = staging_db.read_bytes()
    plain_sha256 = hashlib.sha256(plain_bytes).hexdigest()

    # Capture registered export_artifacts files so fresh-volume restores preserve every download SHA-256 (#7)
    artifact_bundle: dict[str, dict[str, Any]] = {}
    artifact_hashes: dict[str, str] = {}
    st_conn = sqlite3.connect(str(staging_db))
    st_conn.row_factory = sqlite3.Row
    try:
        has_arts = st_conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='export_artifacts'"
        ).fetchone()
        if has_arts is not None:
            for arow in st_conn.execute(
                "SELECT artifact_id, period_ym, artifact_type, filename, file_path, media_type, sha256 FROM export_artifacts ORDER BY artifact_id"
            ).fetchall():
                fpath = Path(str(arow["file_path"]))
                if fpath.exists() and fpath.is_file():
                    raw_art = fpath.read_bytes()
                    actual_art_sha = hashlib.sha256(raw_art).hexdigest()
                    if actual_art_sha != str(arow["sha256"]):
                        raise RuntimeError(
                            f"Export artifact {arow['artifact_id']} checksum mismatch before backup"
                        )
                    aid = str(arow["artifact_id"])
                    artifact_hashes[aid] = actual_art_sha
                    artifact_bundle[aid] = {
                        "artifact_id": aid,
                        "period_ym": str(arow["period_ym"]),
                        "artifact_type": str(arow["artifact_type"]),
                        "filename": str(arow["filename"]),
                        "media_type": str(arow["media_type"]),
                        "sha256": actual_art_sha,
                        "content_b64": base64.b64encode(raw_art).decode("ascii"),
                    }
    finally:
        st_conn.close()

    artifacts_archive_name: str | None = None
    artifacts_archive_sha: str | None = None
    if artifact_bundle:
        raw_bundle = json.dumps(artifact_bundle, sort_keys=True).encode("utf-8")
        if pii_vault is not None:
            artifacts_archive_name = "openfavr_artifacts.json.enc"
            art_bytes = pii_vault.encrypt_blob(raw_bundle, aad="openfavr-artifacts-v1")
        else:
            artifacts_archive_name = "openfavr_artifacts.json"
            art_bytes = raw_bundle
        (out / artifacts_archive_name).write_bytes(art_bytes)
        artifacts_archive_sha = hashlib.sha256(art_bytes).hexdigest()

    if pii_vault is not None:
        archive_path = out / "openfavr_backup.sqlite.enc"
        archive_bytes = pii_vault.encrypt_blob(plain_bytes, aad="openfavr-backup-v1")
        archive_path.write_bytes(archive_bytes)
        staging_db.unlink()
        encrypted = True
    else:
        archive_path = staging_db
        archive_bytes = plain_bytes
        encrypted = False

    manifest = {
        "schema_version": "1.1",
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "archive_filename": archive_path.name,
        "archive_sha256": hashlib.sha256(archive_bytes).hexdigest(),
        "plaintext_sqlite_sha256": plain_sha256,
        "encrypted": encrypted,
        "key_id": pii_vault.key_id if pii_vault is not None else None,
        "audit_chain_intact": chain_ok,
        "audit_event_count": event_count,
        "artifacts_archive": artifacts_archive_name,
        "artifacts_archive_sha256": artifacts_archive_sha,
        "artifact_count": len(artifact_bundle),
        "artifact_hashes": artifact_hashes,
    }
    manifest_path = out / "backup_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return {
        "backup_dir": str(out.resolve()),
        "archive_path": str(archive_path.resolve()),
        "manifest_path": str(manifest_path.resolve()),
        **manifest,
    }


def restore_verified_backup(
    backup_dir: Path | str,
    target_db_path: Path | str,
    pii_vault: PiiVault | None = None,
    restore_export_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Verify archive SHA-256, decrypt to staging DB + artifacts, verify chain & hashes BEFORE atomic swap."""
    bdir = Path(backup_dir)
    manifest = json.loads((bdir / "backup_manifest.json").read_text(encoding="utf-8"))
    archive_path = bdir / manifest["archive_filename"]
    archive_bytes = archive_path.read_bytes()

    actual_arch_sha = hashlib.sha256(archive_bytes).hexdigest()
    if actual_arch_sha != manifest["archive_sha256"]:
        raise RuntimeError(
            f"Backup archive SHA-256 mismatch: expected {manifest['archive_sha256']}, got {actual_arch_sha}"
        )

    if manifest["encrypted"]:
        if pii_vault is None:
            raise RuntimeError("Backup is encrypted; PiiVault key is required to restore")
        plain_bytes = pii_vault.decrypt_blob(archive_bytes, aad="openfavr-backup-v1")
    else:
        plain_bytes = archive_bytes

    actual_plain_sha = hashlib.sha256(plain_bytes).hexdigest()
    if actual_plain_sha != manifest["plaintext_sqlite_sha256"]:
        raise RuntimeError("Restored SQLite SHA-256 mismatch")

    artifact_bundle: dict[str, dict[str, Any]] = {}
    art_name = manifest.get("artifacts_archive")
    if art_name:
        art_arch_bytes = (bdir / str(art_name)).read_bytes()
        expected_art_arch_sha = manifest.get("artifacts_archive_sha256")
        if expected_art_arch_sha and hashlib.sha256(art_arch_bytes).hexdigest() != expected_art_arch_sha:
            raise RuntimeError("Backup artifacts archive SHA-256 mismatch; destination untouched")
        if manifest["encrypted"]:
            if pii_vault is None:
                raise RuntimeError("Backup artifacts archive is encrypted; PiiVault key required")
            raw_art_json = pii_vault.decrypt_blob(art_arch_bytes, aad="openfavr-artifacts-v1")
        else:
            raw_art_json = art_arch_bytes
        artifact_bundle = json.loads(raw_art_json.decode("utf-8"))

    dst = Path(target_db_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    staged = dst.parent / f".{dst.name}.restore_staging_{secrets.token_hex(4)}.sqlite"
    staged.write_bytes(plain_bytes)
    restored_artifacts = 0
    exp_dir = (
        Path(restore_export_dir)
        if restore_export_dir is not None and str(restore_export_dir).strip()
        else Path(os.environ.get("OPENFAVR_EXPORT_DIR", "").strip() or (dst.parent / "exports"))
    )
    try:
        _check_sqlite_integrity(staged)
        chain_ok, event_count = AuthStore(staged).verify_audit_chain()
        if not chain_ok:
            raise RuntimeError(
                f"Staged backup failed audit hash-chain verification at event seq_id={event_count}; destination untouched"
            )
        expected_cnt = manifest.get("audit_event_count")
        if expected_cnt is not None and int(event_count) != int(expected_cnt):
            raise RuntimeError(
                f"Staged backup audit_event_count={event_count} does not match manifest={expected_cnt}; destination untouched"
            )
        if artifact_bundle:
            exp_dir.mkdir(parents=True, exist_ok=True)
            r_conn = sqlite3.connect(str(staged))
            try:
                expected_hashes = manifest.get("artifact_hashes") or {}
                for aid, entry in artifact_bundle.items():
                    file_bytes = base64.b64decode(entry["content_b64"])
                    file_sha = hashlib.sha256(file_bytes).hexdigest()
                    if expected_hashes.get(aid) and file_sha != expected_hashes[aid]:
                        raise RuntimeError(f"Restored artifact {aid} checksum mismatch")
                    if file_sha != entry["sha256"]:
                        raise RuntimeError(f"Restored artifact {aid} embedded checksum mismatch")
                    out_file = (exp_dir / Path(entry["filename"]).name).resolve()
                    out_file.write_bytes(file_bytes)
                    r_conn.execute(
                        "UPDATE export_artifacts SET file_path = ? WHERE artifact_id = ?",
                        (str(out_file), aid),
                    )
                    restored_artifacts += 1
                r_conn.commit()
            finally:
                r_conn.close()
        os.replace(staged, dst)
    finally:
        if staged.exists():
            staged.unlink(missing_ok=True)

    return {
        "target_db_path": str(dst.resolve()),
        "encrypted": bool(manifest["encrypted"]),
        "plaintext_sqlite_sha256": actual_plain_sha,
        "audit_chain_intact": chain_ok,
        "audit_event_count": event_count,
        "restored_artifacts": restored_artifacts,
        "export_dir": str(exp_dir.resolve()),
    }


def purge_expired_pii(
    ledger: FavrLedger,
    auth_store: AuthStore,
    as_of_date: date,
    min_retention_years: int = 7,
) -> dict[str, Any]:
    """Anonymize separated employee PII & delete documents strictly older than IRS 7-year floor."""
    if min_retention_years < 7:
        raise ValueError(
            f"Refusing purge with min_retention_years={min_retention_years}: "
            "IRS Rev. Proc. 2019-46 & employment tax audit retention requires >= 7 years."
        )

    try:
        cutoff = date(as_of_date.year - min_retention_years, as_of_date.month, as_of_date.day)
    except ValueError:
        cutoff = date(as_of_date.year - min_retention_years, as_of_date.month, 28)
    cutoff_iso = cutoff.isoformat()
    employees = ledger.list_employees()
    purged_ids: list[str] = []
    docs_deleted = 0
    docs_retained_recent = 0
    declarations_redacted = 0
    trips_redacted = 0

    for emp in employees:
        eff_term = emp.termination_date
        for ev in ledger.list_events(emp.employee_id):
            if ev["event_type"] == "termination":
                eff_term = ev["effective_date"]
            elif ev["event_type"] in {"rehire", "hire"} and eff_term is not None and ev["effective_date"] >= eff_term:
                eff_term = None

        if eff_term is None or eff_term > cutoff:
            continue

        if not emp.name.startswith("[PURGED_"):
            anonymized = emp.model_copy(
                update={
                    "name": f"[PURGED_{emp.employee_id}]",
                    "termination_date": eff_term,
                    "residence": emp.residence.model_copy(update={"city": "REDACTED", "zip_code": "00000"}),
                    "driving_territory": emp.driving_territory.model_copy(update={"city": "REDACTED", "zip_code": "00000"}),
                }
            )
            ledger.upsert_employee(anonymized)
            purged_ids.append(emp.employee_id)

        with ledger._connect() as conn:
            cur = conn.execute(
                "DELETE FROM encrypted_documents WHERE employee_id = ? AND substr(created_at, 1, 10) <= ?",
                (emp.employee_id, cutoff_iso),
            )
            docs_deleted += cur.rowcount
            rem = conn.execute(
                "SELECT COUNT(*) AS c FROM encrypted_documents WHERE employee_id = ?",
                (emp.employee_id,),
            ).fetchone()
            docs_retained_recent += int(rem["c"]) if rem else 0

            decl_rows = conn.execute(
                """
                SELECT decl_id, declaration_json FROM declarations
                WHERE employee_id = ?
                  AND submitted_date <= ?
                  AND (policy_expiration_date IS NULL OR policy_expiration_date <= ?)
                """,
                (emp.employee_id, cutoff_iso, cutoff_iso),
            ).fetchall()
            for dr in decl_rows:
                decl = VehicleDeclaration.model_validate_json(
                    ledger._unseal_text(dr["declaration_json"], aad=f"decl:{dr['decl_id']}")
                )
                new_vin = "[PURGED]" if decl.vin else ""
                new_signer = "REDACTED" if decl.signer_name else ""
                if decl.vin != new_vin or decl.signer_name != new_signer:
                    red_decl = decl.model_copy(update={"vin": new_vin, "signer_name": new_signer})
                    sealed_decl = ledger._seal_text(red_decl.model_dump_json(), aad=f"decl:{dr['decl_id']}")
                    conn.execute(
                        "UPDATE declarations SET declaration_json = ? WHERE decl_id = ?",
                        (sealed_decl, dr["decl_id"]),
                    )
                    declarations_redacted += 1

            trip_rows = conn.execute(
                "SELECT trip_id, trip_json FROM mileage_trips WHERE employee_id = ? AND trip_date <= ?",
                (emp.employee_id, cutoff_iso),
            ).fetchall()
            for tr in trip_rows:
                trip = MileageTrip.model_validate_json(
                    ledger._unseal_text(tr["trip_json"], aad=f"trip:{tr['trip_id']}")
                )
                if (
                    trip.origin != "REDACTED"
                    or trip.destination != "REDACTED"
                    or trip.business_purpose != "REDACTED"
                ):
                    red_trip = trip.model_copy(
                        update={"origin": "REDACTED", "destination": "REDACTED", "business_purpose": "REDACTED"}
                    )
                    sealed_trip = ledger._seal_text(red_trip.model_dump_json(), aad=f"trip:{tr['trip_id']}")
                    conn.execute(
                        "UPDATE mileage_trips SET trip_json = ? WHERE trip_id = ?",
                        (sealed_trip, tr["trip_id"]),
                    )
                    trips_redacted += 1

    auth_store.append_audit_event(
        actor_user_id="system_retention",
        actor_role="admin",
        action="retention_pii_purged",
        target_id=cutoff_iso,
        payload={
            "cutoff_date": cutoff_iso,
            "min_retention_years": min_retention_years,
            "purged_employee_count": len(purged_ids),
            "documents_deleted": docs_deleted,
            "documents_retained_recent": docs_retained_recent,
            "declarations_redacted": declarations_redacted,
            "trips_redacted": trips_redacted,
        },
    )
    return {
        "as_of_date": as_of_date.isoformat(),
        "cutoff_date": cutoff_iso,
        "min_retention_years": min_retention_years,
        "purged_employee_ids": purged_ids,
        "documents_deleted": docs_deleted,
        "documents_retained_recent": docs_retained_recent,
        "declarations_redacted": declarations_redacted,
        "trips_redacted": trips_redacted,
    }

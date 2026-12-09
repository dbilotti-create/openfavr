"""Self-proving audit bundle exporter and zero-DB offline verifier (Rung 3 / v1.0.0)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import shutil
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from .auth import _compute_entry_hash
from .data_loader import SnapshotStore
from .merkle_tsa import (
    LocalTsaAuthority,
    build_merkle_tree,
    request_rfc3161_timestamp,
    verify_merkle_inclusion_proof,
    verify_rfc3161_response,
)
from .models import q_cent
from .portal import FavrPortalService


def _canonical_json_bytes(obj: Any) -> bytes:
    return (json.dumps(obj, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8")


def _safe_rel_path(root: Path, rel: str) -> Path:
    root_res = root.resolve()
    target = (root_res / rel).resolve()
    if not target.is_relative_to(root_res) or target == root_res:
        raise ValueError(f"Unsafe bundle path traversal attempt: {rel!r}")
    return target


def _verify_offline_audit_events(events: list[dict[str, Any]]) -> tuple[bool, int, str]:
    expected_prev = "GENESIS"
    expected_seq = 1
    for r in events:
        seq_id = int(r["seq_id"])
        if seq_id != expected_seq:
            return False, seq_id, f"Non-sequential audit seq_id {seq_id} != {expected_seq}"
        expected_seq += 1
        if str(r["prev_hash"]) != expected_prev:
            return False, seq_id, f"Broken audit prev_hash chain at seq_id={seq_id}"
        payload_sha = hashlib.sha256(str(r["payload_json"]).encode("utf-8")).hexdigest()
        if not hmac.compare_digest(payload_sha, str(r["payload_sha256"])):
            return False, seq_id, f"Audit payload SHA-256 mismatch at seq_id={seq_id}"
        expected_entry = _compute_entry_hash(
            str(r["prev_hash"]),
            str(r["timestamp_utc"]),
            str(r["actor_user_id"]),
            str(r["actor_role"]),
            str(r["action"]),
            str(r["target_id"]),
            str(r["payload_sha256"]),
        )
        if not hmac.compare_digest(str(r["entry_hash"]), expected_entry):
            return False, seq_id, f"Audit entry_hash mismatch at seq_id={seq_id}"
        expected_prev = str(r["entry_hash"])
    return True, len(events), ""


def _verify_offline_penny_tie_out(
    *,
    period_closes: list[dict[str, Any]],
    line_items: list[dict[str, Any]],
    w2_summary: list[dict[str, Any]],
    quarterly_941: list[dict[str, Any]],
    tax_year: int,
) -> tuple[bool, Decimal, list[str]]:
    errors: list[str] = []
    closes_yr = [c for c in period_closes if int(c["tax_year"]) == tax_year]
    close_periods = {str(c["period_ym"]) for c in closes_yr}
    items_yr = [li for li in line_items if str(li["period_ym"]) in close_periods]

    # 1. Line items -> Period closes
    by_period: dict[str, list[dict[str, Any]]] = {p: [] for p in close_periods}
    for li in items_yr:
        by_period.setdefault(str(li["period_ym"]), []).append(li)
    for cl in closes_yr:
        p = str(cl["period_ym"])
        p_rows = by_period.get(p, [])
        tf_sum = q_cent(sum((Decimal(str(r["tax_free_reimbursement"])) for r in p_rows), Decimal("0.00")))
        tx_sum = q_cent(
            sum(
                (Decimal(str(r["taxable_high_mileage_wages"])) + Decimal(str(r["taxable_noncompliant_excess"])) for r in p_rows),
                Decimal("0.00"),
            )
        )
        tu_sum = q_cent(sum((Decimal(str(r["ca_2802_true_up"])) for r in p_rows), Decimal("0.00")))
        if tf_sum != q_cent(Decimal(str(cl["total_tax_free"]))):
            errors.append(f"{p}: line_items tax_free={tf_sum} != close={cl['total_tax_free']}")
        if tx_sum != q_cent(Decimal(str(cl["total_taxable_wages"]))):
            errors.append(f"{p}: line_items taxable={tx_sum} != close={cl['total_taxable_wages']}")
        if tu_sum != q_cent(Decimal(str(cl["total_true_up"]))):
            errors.append(f"{p}: line_items true_up={tu_sum} != close={cl['total_true_up']}")

    # 2. Line items -> Annual W-2 summary (per employee & grand total)
    w2_by_emp = {str(w["employee_id"]): w for w in w2_summary}
    li_tf_by_emp: dict[str, Decimal] = {}
    li_tx_by_emp: dict[str, Decimal] = {}
    for li in items_yr:
        eid = str(li["employee_id"])
        li_tf_by_emp[eid] = q_cent(li_tf_by_emp.get(eid, Decimal("0.00")) + Decimal(str(li["tax_free_reimbursement"])))
        li_tx_by_emp[eid] = q_cent(
            li_tx_by_emp.get(eid, Decimal("0.00"))
            + Decimal(str(li["taxable_high_mileage_wages"]))
            + Decimal(str(li["taxable_noncompliant_excess"]))
        )

    for eid in sorted(set(li_tf_by_emp) | set(w2_by_emp)):
        w = w2_by_emp.get(eid)
        if w is None:
            errors.append(f"W-2 summary missing employee {eid}")
            continue
        w_tf = q_cent(Decimal(str(w["annual_nontaxable_reimbursement"])))
        w_tx = q_cent(Decimal(str(w["w2_box_1_3_5_taxable"])))
        if w_tf != li_tf_by_emp.get(eid, Decimal("0.00")):
            errors.append(f"W-2 nontaxable drift for {eid}: w2={w_tf} vs items={li_tf_by_emp.get(eid)}")
        if w_tx != li_tx_by_emp.get(eid, Decimal("0.00")):
            errors.append(f"W-2 taxable drift for {eid}: w2={w_tx} vs items={li_tx_by_emp.get(eid)}")

    total_li_all = q_cent(
        sum(li_tf_by_emp.values(), Decimal("0.00")) + sum(li_tx_by_emp.values(), Decimal("0.00"))
    )
    total_w2_all = q_cent(
        sum(
            (Decimal(str(w["annual_nontaxable_reimbursement"])) + Decimal(str(w["w2_box_1_3_5_taxable"])) for w in w2_summary),
            Decimal("0.00"),
        )
    )
    total_q_taxable = q_cent(sum((Decimal(str(q["total_taxable_wages_941"])) for q in quarterly_941), Decimal("0.00")))
    w2_tx_all = q_cent(sum((Decimal(str(w["w2_box_1_3_5_taxable"])) for w in w2_summary), Decimal("0.00")))
    if total_q_taxable != w2_tx_all:
        errors.append(f"Form 941 taxable sum={total_q_taxable} != W-2 Box 1/3/5 sum={w2_tx_all}")

    penny_drift = abs(q_cent(total_w2_all - total_li_all))
    return len(errors) == 0, penny_drift, errors


def export_self_proving_bundle(
    svc: FavrPortalService,
    token: str | None,
    *,
    program_id: str = "MAIN",
    tax_year: int = 2026,
    output_dir: Path | str,
    tsa_url: str | None = None,
    local_tsa: LocalTsaAuthority | None = None,
    transport: httpx.BaseTransport | None = None,
    actor_user_id: str | None = None,
    actor_role: str = "auditor",
) -> dict[str, Any]:
    """Export a zero-DB self-proving bundle anchored via RFC 6962 Merkle tree + RFC 3161 TSA."""
    if token is not None or actor_user_id is None:
        principal = svc.auth.require_role(token, {"auditor", "admin", "payroll"})
        eff_actor = principal.user_id
        eff_role = principal.role
    else:
        eff_actor = actor_user_id
        eff_role = actor_role

    out = Path(output_dir)
    if out.exists():
        shutil.rmtree(out)
    artifacts_out = out / "artifacts"
    artifacts_out.mkdir(parents=True, exist_ok=True)

    store = svc._store(program_id=program_id)
    audit_events = svc.auth.list_audit_events(limit=1_000_000)
    closes = [c for c in svc.ledger.list_period_closes() if int(c["tax_year"]) == tax_year]
    line_items = svc.ledger.list_all_period_line_items(tax_year=tax_year)
    w2_summary = svc.ledger.annual_w2_summary(tax_year)
    quarterly_941 = [svc.ledger.quarterly_941_summary(tax_year, q) for q in range(1, 5)]
    docs_manifest = svc.ledger.list_document_metadata()

    core_files: dict[str, bytes] = {
        "audit_events.json": _canonical_json_bytes(audit_events),
        "period_closes.json": _canonical_json_bytes(closes),
        "period_line_items.json": _canonical_json_bytes(line_items),
        "w2_summary.json": _canonical_json_bytes(w2_summary),
        "quarterly_941.json": _canonical_json_bytes(quarterly_941),
        "documents_manifest.json": _canonical_json_bytes(docs_manifest),
    }

    registered = svc.ledger.list_export_artifacts()
    used_names: set[str] = set()
    for art in registered:
        src_path = Path(art["file_path"])
        if not src_path.exists():
            continue
        base_name = Path(art["filename"]).name
        if base_name in used_names:
            base_name = f"{art['period_ym']}_{art['artifact_id']}_{base_name}"
        used_names.add(base_name)
        rel = f"artifacts/{base_name}"
        core_files[rel] = src_path.read_bytes()

    file_hashes: dict[str, str] = {}
    for rel, raw in sorted(core_files.items()):
        target = _safe_rel_path(out, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        file_hashes[rel] = hashlib.sha256(raw).hexdigest()

    bundle_manifest = {
        "schema_version": "openfavr-self-proving-1.0",
        "program_id": program_id,
        "tax_year": tax_year,
        "snapshot_id": store.snapshot_id,
        "snapshot_manifest_sha256": store.manifest_sha256,
        "file_sha256": file_hashes,
    }
    manifest_bytes = _canonical_json_bytes(bundle_manifest)
    _safe_rel_path(out, "bundle_manifest.json").write_bytes(manifest_bytes)

    # Merkle leaves cover every file in core_files + bundle_manifest.json + every audit_event row
    merkle_inputs: list[tuple[str, bytes]] = [
        ("bundle_manifest.json", manifest_bytes),
        *sorted(core_files.items()),
        *[
            (f"audit_event:{int(ev['seq_id']):08d}", _canonical_json_bytes(ev))
            for ev in audit_events
        ],
    ]
    tree = build_merkle_tree(merkle_inputs)
    _safe_rel_path(out, "merkle_proof.json").write_bytes(_canonical_json_bytes(tree))

    tsa_res = request_rfc3161_timestamp(
        tree["root_hex"],
        tsa_url=tsa_url,
        local_tsa=local_tsa,
        transport=transport,
    )
    _safe_rel_path(out, "anchor.tsq").write_bytes(base64.b64decode(tsa_res["tsq_b64"]))
    _safe_rel_path(out, "anchor.tsr").write_bytes(base64.b64decode(tsa_res["tsr_b64"]))
    _safe_rel_path(out, "tsa_cert.pem").write_text(str(tsa_res["tsa_cert_pem"]), encoding="ascii")

    anchor_doc = {
        "merkle_root_sha256": tsa_res["merkle_root_sha256"],
        "leaf_count": tree["leaf_count"],
        "tsa_provider": tsa_res["tsa_provider"],
        "serial_number": tsa_res["serial_number"],
        "gen_time_utc": tsa_res["gen_time_utc"],
        "nonce": tsa_res["nonce"],
        "tsa_subject": tsa_res["tsa_subject"],
        "tsa_cert_sha256": tsa_res["tsa_cert_sha256"],
        "verified": tsa_res["verified"],
    }
    _safe_rel_path(out, "rfc3161_anchor.json").write_bytes(_canonical_json_bytes(anchor_doc))

    anchor_id = f"ANCHOR-{tax_year}-{uuid.uuid4().hex[:8]}"
    svc.ledger.record_merkle_anchor(
        anchor_id=anchor_id,
        tax_year=tax_year,
        merkle_root_sha256=tree["root_hex"],
        leaf_count=tree["leaf_count"],
        tsa_provider=str(tsa_res["tsa_provider"]),
        serial_number=str(tsa_res["serial_number"]),
        gen_time_utc=str(tsa_res["gen_time_utc"]),
        bundle_dir=str(out.resolve()),
        anchor_payload=anchor_doc,
    )
    svc.auth.append_audit_event(
        eff_actor,
        eff_role,
        "merkle_tsa_anchored",
        anchor_id,
        {
            "tax_year": tax_year,
            "merkle_root_sha256": tree["root_hex"],
            "leaf_count": tree["leaf_count"],
            "tsa_provider": tsa_res["tsa_provider"],
            "serial_number": tsa_res["serial_number"],
        },
    )
    return {
        "anchor_id": anchor_id,
        "bundle_dir": str(out.resolve()),
        "tax_year": tax_year,
        "merkle_root_sha256": tree["root_hex"],
        "leaf_count": tree["leaf_count"],
        "artifact_count": len(used_names),
        "rfc3161_anchor": anchor_doc,
    }


def verify_self_proving_bundle(
    bundle_dir: Path | str,
    *,
    trusted_tsa_cert_pem: str | None = None,
    snapshot_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Independently verify a sealed OpenFAVR audit bundle with ZERO database or server access."""
    root = Path(bundle_dir)
    errors: list[str] = []

    if not root.is_dir():
        return {"verified": False, "errors": [f"Bundle directory not found: {root}"]}

    required = [
        "bundle_manifest.json",
        "merkle_proof.json",
        "rfc3161_anchor.json",
        "anchor.tsr",
        "tsa_cert.pem",
        "audit_events.json",
        "period_closes.json",
        "period_line_items.json",
        "w2_summary.json",
        "quarterly_941.json",
    ]
    for req in required:
        if not (root / req).exists():
            errors.append(f"Missing required bundle file: {req}")
    if errors:
        return {"verified": False, "errors": errors}

    manifest_bytes = (root / "bundle_manifest.json").read_bytes()
    manifest = json.loads(manifest_bytes.decode("utf-8"))
    tax_year = int(manifest["tax_year"])
    file_hashes = dict(manifest.get("file_sha256", {}))

    # 1. Verify SHA-256 of every manifested artifact & core file
    raw_by_rel: dict[str, bytes] = {"bundle_manifest.json": manifest_bytes}
    for rel, expected_sha in sorted(file_hashes.items()):
        try:
            target = _safe_rel_path(root, rel)
        except ValueError as exc:
            errors.append(str(exc))
            continue
        if not target.is_file():
            errors.append(f"Manifested file missing: {rel}")
            continue
        raw = target.read_bytes()
        raw_by_rel[rel] = raw
        actual_sha = hashlib.sha256(raw).hexdigest()
        if not hmac.compare_digest(actual_sha, str(expected_sha)):
            errors.append(f"SHA-256 mismatch for {rel}: actual={actual_sha} != manifest={expected_sha}")

    # 2. Verify offline audit_events hash chain
    audit_events = json.loads((root / "audit_events.json").read_text(encoding="utf-8"))
    chain_ok, chain_cnt, chain_err = _verify_offline_audit_events(audit_events)
    if not chain_ok:
        errors.append(chain_err)

    # 3. Recompute RFC 6962 Merkle tree from disk bytes & verify stored merkle_proof.json
    merkle_doc = json.loads((root / "merkle_proof.json").read_text(encoding="utf-8"))
    disk_leaves: list[tuple[str, bytes]] = [
        *[(rel, raw) for rel, raw in sorted(raw_by_rel.items())],
        *[
            (f"audit_event:{int(ev['seq_id']):08d}", _canonical_json_bytes(ev))
            for ev in audit_events
        ],
    ]
    recomputed = build_merkle_tree(disk_leaves)
    stored_root = str(merkle_doc.get("root_hex", ""))
    if not hmac.compare_digest(recomputed["root_hex"], stored_root):
        errors.append(
            f"Merkle root mismatch: recomputed={recomputed['root_hex']} != stored={stored_root}"
        )

    proofs_by_key = dict(merkle_doc.get("proofs_by_key", {}))
    disk_map = dict(disk_leaves)
    if set(proofs_by_key) != set(disk_map):
        errors.append("Merkle proof keys do not match bundle contents on disk")
    else:
        for key, payload in sorted(disk_map.items()):
            if not verify_merkle_inclusion_proof(payload, proofs_by_key[key], stored_root):
                errors.append(f"Merkle inclusion proof failed for leaf '{key}'")
                break

    # 4. Verify RFC 3161 TSA cryptographic token against stored/pinned certificate
    anchor_meta = json.loads((root / "rfc3161_anchor.json").read_text(encoding="utf-8"))
    tsr_der = (root / "anchor.tsr").read_bytes()
    bundled_pem = (root / "tsa_cert.pem").read_text(encoding="ascii")
    trust_pem = trusted_tsa_cert_pem if trusted_tsa_cert_pem is not None else bundled_pem
    raw_nonce = anchor_meta.get("nonce")
    exp_nonce = int(raw_nonce) if str(raw_nonce or "").strip() else None

    tsa_verified_meta: dict[str, Any] = {}
    try:
        tsa_verified_meta = verify_rfc3161_response(
            tsr_der,
            recomputed["root_hex"],
            expected_nonce=exp_nonce,
            trusted_tsa_cert_pem=trust_pem,
        )
    except Exception as exc:
        errors.append(f"RFC 3161 TSA verification failed: {exc}")

    # 5. Offline W-2 / Form 941 / Close Penny Tie-Out
    closes = json.loads((root / "period_closes.json").read_text(encoding="utf-8"))
    line_items = json.loads((root / "period_line_items.json").read_text(encoding="utf-8"))
    w2_summary = json.loads((root / "w2_summary.json").read_text(encoding="utf-8"))
    quarterly_941 = json.loads((root / "quarterly_941.json").read_text(encoding="utf-8"))
    tie_ok, penny_drift, tie_errors = _verify_offline_penny_tie_out(
        period_closes=closes,
        line_items=line_items,
        w2_summary=w2_summary,
        quarterly_941=quarterly_941,
        tax_year=tax_year,
    )
    if not tie_ok:
        errors.extend(tie_errors)

    # 6. Optional local immutable snapshot verification
    snapshot_verified = False
    if snapshot_dir is not None:
        store = SnapshotStore(Path(snapshot_dir), verify=True)
        if not hmac.compare_digest(store.manifest_sha256, str(manifest.get("snapshot_manifest_sha256", ""))):
            errors.append(
                f"Snapshot manifest SHA-256 mismatch: {store.manifest_sha256} != {manifest.get('snapshot_manifest_sha256')}"
            )
        else:
            snapshot_verified = True

    return {
        "verified": len(errors) == 0,
        "tax_year": tax_year,
        "merkle_root_sha256": recomputed["root_hex"],
        "leaf_count": recomputed["leaf_count"],
        "audit_events_verified": chain_cnt if chain_ok else 0,
        "w2_penny_drift": str(penny_drift),
        "tsa_serial_number": tsa_verified_meta.get("serial_number", ""),
        "tsa_gen_time_utc": tsa_verified_meta.get("gen_time_utc", ""),
        "snapshot_verified": snapshot_verified,
        "errors": errors,
    }

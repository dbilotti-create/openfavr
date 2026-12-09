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


EXPECTED_CLOSE_ARTIFACT_TYPES: tuple[str, ...] = (
    "gusto_csv",
    "adp_csv",
    "rippling_csv",
    "gl_csv",
    "plan_pdf",
)


def _close_program_ids(close_row: dict[str, Any]) -> set[str]:
    """Extract the set of profile/program IDs recorded in a sealed period_close row."""
    pids: set[str] = set()
    raw_snap = close_row.get("policy_snapshot_json")
    if isinstance(raw_snap, str) and raw_snap.strip():
        try:
            snap = json.loads(raw_snap)
            pids.update(str(k) for k in snap.get("programs", {}).keys())
            pids.update(str(k) for k in snap.get("profile_verdicts", {}).keys())
        except Exception:
            pass
    elif isinstance(raw_snap, dict):
        pids.update(str(k) for k in raw_snap.get("programs", {}).keys())
        pids.update(str(k) for k in raw_snap.get("profile_verdicts", {}).keys())
    if close_row.get("program_id"):
        pids.add(str(close_row["program_id"]))
    return pids or {"MAIN"}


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
    if not closes_yr:
        errors.append(f"No sealed period closes present for tax_year={tax_year}")
    for c in period_closes:
        if int(c["tax_year"]) != tax_year:
            errors.append(f"Cross-year period close {c['period_ym']} (tax_year={c['tax_year']}) in {tax_year} bundle")
    close_periods = {str(c["period_ym"]) for c in closes_yr}
    for li in line_items:
        p_li = str(li["period_ym"])
        if not p_li.startswith(f"{tax_year:04d}-") or p_li not in close_periods:
            errors.append(f"Out-of-scope line item period_ym={p_li} for tax_year={tax_year}")
    for q in quarterly_941:
        if int(q["tax_year"]) != tax_year:
            errors.append(f"Cross-year Form 941 row tax_year={q['tax_year']} in {tax_year} bundle")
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

    out_base = Path(output_dir)
    prog_req = program_id.strip() or "MAIN"
    store = svc._store(program_id=prog_req)
    audit_events = svc.auth.list_audit_events(limit=1_000_000)

    all_year_closes = [c for c in svc.ledger.list_period_closes() if int(c["tax_year"]) == tax_year]
    if prog_req.upper() == "ALL":
        closes = all_year_closes
        scope_type = "employer_wide_shared"
    else:
        closes = [
            c
            for c in all_year_closes
            if prog_req in _close_program_ids(c) or "ALL" in _close_program_ids(c)
        ]
        scope_type = (
            "employer_wide_shared"
            if any(len(_close_program_ids(c)) > 1 or "ALL" in _close_program_ids(c) for c in closes)
            else "single_program"
        )
    if not closes:
        raise ValueError(f"No sealed period closes found for tax_year={tax_year} program_id={prog_req}")

    scoped_periods = {str(c["period_ym"]) for c in closes}
    all_year_periods = {str(c["period_ym"]) for c in all_year_closes}
    line_items = [
        li
        for li in svc.ledger.list_all_period_line_items(tax_year=tax_year)
        if str(li["period_ym"]) in scoped_periods
    ]
    quarterly_941 = [
        {
            "tax_year": tax_year,
            "quarter": q,
            "months_closed": [c["period_ym"] for c in closes if int(c["quarter"]) == q],
            "total_tax_free_reimbursements": str(
                q_cent(sum((Decimal(c["total_tax_free"]) for c in closes if int(c["quarter"]) == q), Decimal("0.00")))
            ),
            "total_taxable_wages_941": str(
                q_cent(sum((Decimal(c["total_taxable_wages"]) for c in closes if int(c["quarter"]) == q), Decimal("0.00")))
            ),
            "total_ca_2802_true_up": str(
                q_cent(sum((Decimal(c["total_true_up"]) for c in closes if int(c["quarter"]) == q), Decimal("0.00")))
            ),
            "total_employer_fica": str(
                q_cent(sum((Decimal(c["total_employer_fica"]) for c in closes if int(c["quarter"]) == q), Decimal("0.00")))
            ),
        }
        for q in range(1, 5)
    ]
    if scoped_periods == all_year_periods:
        w2_summary = svc.ledger.annual_w2_summary(tax_year)
    else:
        emp_tf: dict[str, Decimal] = {}
        emp_tx: dict[str, Decimal] = {}
        for li in line_items:
            eid = str(li["employee_id"])
            emp_tf[eid] = q_cent(emp_tf.get(eid, Decimal("0.00")) + Decimal(str(li["tax_free_reimbursement"])))
            emp_tx[eid] = q_cent(
                emp_tx.get(eid, Decimal("0.00"))
                + Decimal(str(li["taxable_high_mileage_wages"]))
                + Decimal(str(li["taxable_noncompliant_excess"]))
            )
        w2_summary = [
            {
                "employee_id": eid,
                "tax_year": tax_year,
                "annual_nontaxable_reimbursement": str(emp_tf[eid]),
                "w2_box_1_3_5_taxable": str(emp_tx[eid]),
            }
            for eid in sorted(emp_tf)
        ]

    # Pre-TSA completeness & digest verification against sealed period close registry
    registered_in_scope = sorted(
        [a for a in svc.ledger.list_export_artifacts() if str(a["period_ym"]) in scoped_periods],
        key=lambda a: (str(a["period_ym"]), str(a["artifact_id"])),
    )
    by_period_type: dict[tuple[str, str], dict[str, Any]] = {}
    for art in registered_in_scope:
        by_period_type[(str(art["period_ym"]), str(art["artifact_type"]))] = art

    for c in closes:
        p_ym = str(c["period_ym"])
        for req_type in EXPECTED_CLOSE_ARTIFACT_TYPES:
            if (p_ym, req_type) not in by_period_type:
                raise ValueError(
                    f"Missing registered '{req_type}' artifact in export_artifacts registry for sealed period {p_ym}"
                )

    docs_manifest = svc.ledger.list_document_metadata()
    core_files: dict[str, bytes] = {
        "audit_events.json": _canonical_json_bytes(audit_events),
        "period_closes.json": _canonical_json_bytes(closes),
        "period_line_items.json": _canonical_json_bytes(line_items),
        "w2_summary.json": _canonical_json_bytes(w2_summary),
        "quarterly_941.json": _canonical_json_bytes(quarterly_941),
        "documents_manifest.json": _canonical_json_bytes(docs_manifest),
    }

    used_names: set[str] = set()
    expected_artifacts_inv: list[dict[str, Any]] = []
    for art in registered_in_scope:
        src_path = Path(art["file_path"])
        if not src_path.is_file():
            raise FileNotFoundError(
                f"Registered {art['artifact_type']} artifact missing on disk for {art['period_ym']}: {src_path}"
            )
        raw = src_path.read_bytes()
        actual_sha = hashlib.sha256(raw).hexdigest()
        expected_sha = str(art["sha256"])
        if not hmac.compare_digest(actual_sha, expected_sha):
            raise ValueError(
                f"SHA-256 mismatch for registered artifact {art['filename']} ({art['period_ym']}): "
                f"actual={actual_sha} != registered={expected_sha}"
            )
        base_name = Path(art["filename"]).name
        if base_name in used_names:
            base_name = f"{art['period_ym']}_{art['artifact_id']}_{base_name}"
        used_names.add(base_name)
        rel = f"artifacts/{base_name}"
        core_files[rel] = raw
        expected_artifacts_inv.append(
            {
                "artifact_id": str(art["artifact_id"]),
                "period_ym": str(art["period_ym"]),
                "artifact_type": str(art["artifact_type"]),
                "rel_path": rel,
                "sha256": actual_sha,
                "byte_size": len(raw),
            }
        )

    expected_inventory = {
        "schema_version": "openfavr-inventory-1.0",
        "tax_year": tax_year,
        "program_id": prog_req,
        "scope_type": scope_type,
        "sealed_periods": sorted(scoped_periods),
        "expected_artifact_types": list(EXPECTED_CLOSE_ARTIFACT_TYPES),
        "expected_artifacts": expected_artifacts_inv,
    }
    core_files["expected_inventory.json"] = _canonical_json_bytes(expected_inventory)

    anchor_id = f"ANCHOR-{tax_year}-{uuid.uuid4().hex[:8]}"
    out_base.mkdir(parents=True, exist_ok=True)
    staging_dir = out_base / f".staging-{anchor_id}-{uuid.uuid4().hex[:6]}"
    final_dir = out_base / anchor_id
    staging_dir.mkdir(parents=True, exist_ok=False)

    try:
        (staging_dir / "artifacts").mkdir(parents=True, exist_ok=True)
        file_hashes: dict[str, str] = {}
        for rel, raw in sorted(core_files.items()):
            target = _safe_rel_path(staging_dir, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            file_hashes[rel] = hashlib.sha256(raw).hexdigest()

        bundle_manifest = {
            "schema_version": "openfavr-self-proving-1.1",
            "anchor_id": anchor_id,
            "program_id": prog_req,
            "scope_type": scope_type,
            "tax_year": tax_year,
            "sealed_periods": sorted(scoped_periods),
            "snapshot_id": store.snapshot_id,
            "snapshot_manifest_sha256": store.manifest_sha256,
            "file_sha256": file_hashes,
        }
        manifest_bytes = _canonical_json_bytes(bundle_manifest)
        _safe_rel_path(staging_dir, "bundle_manifest.json").write_bytes(manifest_bytes)

        merkle_inputs: list[tuple[str, bytes]] = [
            ("bundle_manifest.json", manifest_bytes),
            *sorted(core_files.items()),
            *[
                (f"audit_event:{int(ev['seq_id']):08d}", _canonical_json_bytes(ev))
                for ev in audit_events
            ],
        ]
        tree = build_merkle_tree(merkle_inputs)
        _safe_rel_path(staging_dir, "merkle_proof.json").write_bytes(_canonical_json_bytes(tree))

        tsa_res = request_rfc3161_timestamp(
            tree["root_hex"],
            tsa_url=tsa_url,
            local_tsa=local_tsa,
            transport=transport,
        )
        _safe_rel_path(staging_dir, "anchor.tsq").write_bytes(base64.b64decode(tsa_res["tsq_b64"]))
        _safe_rel_path(staging_dir, "anchor.tsr").write_bytes(base64.b64decode(tsa_res["tsr_b64"]))
        _safe_rel_path(staging_dir, "tsa_cert.pem").write_text(str(tsa_res["tsa_cert_pem"]), encoding="ascii")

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
        _safe_rel_path(staging_dir, "rfc3161_anchor.json").write_bytes(_canonical_json_bytes(anchor_doc))

        pre_pub_check = verify_self_proving_bundle(
            staging_dir,
            trusted_tsa_cert_pem=str(tsa_res["tsa_cert_pem"]),
            expected_tax_year=tax_year,
            expected_program_id=prog_req,
        )
        if not pre_pub_check["verified"]:
            raise RuntimeError(f"Pre-publish bundle verification failed: {pre_pub_check['errors']}")

        from .audit_passport import build_audit_passport_html

        build_audit_passport_html(staging_dir)
        staging_dir.rename(final_dir)
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise

    svc.ledger.record_merkle_anchor(
        anchor_id=anchor_id,
        tax_year=tax_year,
        merkle_root_sha256=tree["root_hex"],
        leaf_count=tree["leaf_count"],
        tsa_provider=str(tsa_res["tsa_provider"]),
        serial_number=str(tsa_res["serial_number"]),
        gen_time_utc=str(tsa_res["gen_time_utc"]),
        bundle_dir=str(final_dir.resolve()),
        anchor_payload=anchor_doc,
    )
    svc.auth.append_audit_event(
        eff_actor,
        eff_role,
        "merkle_tsa_anchored",
        anchor_id,
        {
            "tax_year": tax_year,
            "program_id": prog_req,
            "scope_type": scope_type,
            "merkle_root_sha256": tree["root_hex"],
            "leaf_count": tree["leaf_count"],
            "tsa_provider": tsa_res["tsa_provider"],
            "serial_number": tsa_res["serial_number"],
            "bundle_dir": str(final_dir.resolve()),
        },
    )
    return {
        "anchor_id": anchor_id,
        "bundle_dir": str(final_dir.resolve()),
        "passport_html": str((final_dir / "audit_passport.html").resolve()),
        "tax_year": tax_year,
        "program_id": prog_req,
        "scope_type": scope_type,
        "merkle_root_sha256": tree["root_hex"],
        "leaf_count": tree["leaf_count"],
        "artifact_count": len(used_names),
        "rfc3161_anchor": anchor_doc,
    }


def verify_self_proving_bundle(
    bundle_dir: Path | str,
    *,
    trusted_tsa_cert_pem: str | None = None,
    ca_bundle_pem: str | None = None,
    snapshot_dir: Path | str | None = None,
    expected_tax_year: int | None = None,
    expected_program_id: str | None = None,
) -> dict[str, Any]:
    """Independently verify a sealed OpenFAVR audit bundle with ZERO database or server access."""
    root = Path(bundle_dir)
    errors: list[str] = []
    trust_errors: list[str] = []

    if not root.is_dir():
        return {
            "verified": False,
            "bundle_integrity_verified": False,
            "completeness_status": "missing_bundle",
            "tsa_trust_status": "unverified",
            "errors": [f"Bundle directory not found: {root}"],
        }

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
        return {
            "verified": False,
            "bundle_integrity_verified": False,
            "completeness_status": "incomplete",
            "tsa_trust_status": "unverified",
            "errors": errors,
        }

    manifest_bytes = (root / "bundle_manifest.json").read_bytes()
    manifest = json.loads(manifest_bytes.decode("utf-8"))
    tax_year = int(manifest["tax_year"])
    manifest_prog = str(manifest.get("program_id", "MAIN"))
    scope_type = str(manifest.get("scope_type", "single_program"))
    file_hashes = dict(manifest.get("file_sha256", {}))

    if expected_tax_year is not None and tax_year != expected_tax_year:
        errors.append(f"Bundle tax_year mismatch: bundle={tax_year} != expected={expected_tax_year}")
    if expected_program_id is not None and expected_program_id.strip():
        exp_p = expected_program_id.strip()
        if exp_p.upper() != "ALL" and manifest_prog.upper() not in {exp_p.upper(), "ALL"}:
            errors.append(f"Bundle program_id mismatch: bundle={manifest_prog} != expected={exp_p}")

    # 1. Verify SHA-256 of every manifested artifact & core file
    raw_by_rel: dict[str, bytes] = {"bundle_manifest.json": manifest_bytes}
    byte_size_by_rel: dict[str, int] = {}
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
        byte_size_by_rel[rel] = len(raw)
        actual_sha = hashlib.sha256(raw).hexdigest()
        if not hmac.compare_digest(actual_sha, str(expected_sha)):
            errors.append(f"SHA-256 mismatch for {rel}: actual={actual_sha} != manifest={expected_sha}")

    # 1b. Verify expected_inventory.json completeness if present (or classify legacy bundle)
    completeness_status = "legacy_no_inventory"
    inv_path = root / "expected_inventory.json"
    if inv_path.is_file() or "expected_inventory.json" in file_hashes:
        if not inv_path.is_file() or "expected_inventory.json" not in file_hashes:
            errors.append("expected_inventory.json missing on disk or absent from bundle_manifest.json")
            completeness_status = "incomplete"
        else:
            inv = json.loads(inv_path.read_text(encoding="utf-8"))
            inv_ok = True
            inv_periods = {str(p) for p in inv.get("sealed_periods", [])}
            exp_items = list(inv.get("expected_artifacts", []))
            by_per_types: dict[str, set[str]] = {p: set() for p in inv_periods}
            for item in exp_items:
                p_ym = str(item.get("period_ym", ""))
                a_type = str(item.get("artifact_type", ""))
                rel_p = str(item.get("rel_path", ""))
                by_per_types.setdefault(p_ym, set()).add(a_type)
                if rel_p not in file_hashes:
                    errors.append(f"Expected artifact {rel_p} missing from bundle_manifest.json")
                    inv_ok = False
                elif not hmac.compare_digest(file_hashes[rel_p], str(item.get("sha256", ""))):
                    errors.append(f"Inventory SHA-256 mismatch for {rel_p}")
                    inv_ok = False
                elif byte_size_by_rel.get(rel_p) != int(item.get("byte_size", -1)):
                    errors.append(f"Inventory byte_size mismatch for {rel_p}")
                    inv_ok = False
            for p_ym in sorted(inv_periods):
                missing_t = set(EXPECTED_CLOSE_ARTIFACT_TYPES) - by_per_types.get(p_ym, set())
                if missing_t:
                    errors.append(f"Incomplete artifact inventory for period {p_ym}: missing {sorted(missing_t)}")
                    inv_ok = False
            completeness_status = "complete" if inv_ok else "incomplete"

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

    # 4. Verify RFC 3161 TSA cryptographic token and separate integrity vs issuer trust
    anchor_meta = json.loads((root / "rfc3161_anchor.json").read_text(encoding="utf-8"))
    tsr_der = (root / "anchor.tsr").read_bytes()
    bundled_pem = (root / "tsa_cert.pem").read_text(encoding="ascii")
    raw_nonce = anchor_meta.get("nonce")
    exp_nonce = int(raw_nonce) if str(raw_nonce or "").strip() else None

    tsa_verified_meta: dict[str, Any] = {}
    try:
        # First verify cryptographic TSR signature & bundled cert consistency
        self_meta = verify_rfc3161_response(
            tsr_der,
            recomputed["root_hex"],
            expected_nonce=exp_nonce,
            trusted_tsa_cert_pem=bundled_pem,
        )
        if trusted_tsa_cert_pem or ca_bundle_pem:
            tsa_verified_meta = verify_rfc3161_response(
                tsr_der,
                recomputed["root_hex"],
                expected_nonce=exp_nonce,
                trusted_tsa_cert_pem=trusted_tsa_cert_pem,
                ca_bundle_pem=ca_bundle_pem,
            )
            tsa_trust_status = str(tsa_verified_meta["tsa_trust_status"])
        else:
            tsa_verified_meta = {**self_meta, "tsa_trust_status": "self_asserted_bundled_cert"}
            tsa_trust_status = "self_asserted_bundled_cert"
    except Exception as exc:
        msg = f"RFC 3161 TSA verification failed: {exc}"
        errors.append(msg)
        trust_errors.append(msg)
        tsa_trust_status = "untrusted_or_invalid"

    # 5. Offline W-2 / Form 941 / Close Penny Tie-Out & scope checks
    closes = json.loads((root / "period_closes.json").read_text(encoding="utf-8"))
    line_items = json.loads((root / "period_line_items.json").read_text(encoding="utf-8"))
    w2_summary = json.loads((root / "w2_summary.json").read_text(encoding="utf-8"))
    quarterly_941 = json.loads((root / "quarterly_941.json").read_text(encoding="utf-8"))
    if expected_program_id and expected_program_id.strip().upper() != "ALL":
        exp_p = expected_program_id.strip()
        exp_p_up = exp_p.upper()
        for cl in closes:
            cl_pids = {p.upper() for p in _close_program_ids(cl)}
            if exp_p_up not in cl_pids and "ALL" not in cl_pids:
                errors.append(f"Close {cl.get('period_ym')} belongs to programs {sorted(_close_program_ids(cl))}, expected {exp_p}")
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

    bundle_integrity_verified = all(e in trust_errors for e in errors) and len(errors) == len(trust_errors)
    tsa_trust_warning = (
        "TSA signature verified only against bundled self-asserted tsa_cert.pem; pass --tsa-cert or --ca-bundle to establish independent issuer trust."
        if tsa_trust_status == "self_asserted_bundled_cert"
        else ""
    )

    return {
        "verified": len(errors) == 0,
        "bundle_integrity_verified": bundle_integrity_verified,
        "completeness_status": completeness_status,
        "tsa_trust_status": tsa_trust_status,
        "tsa_trust_warning": tsa_trust_warning,
        "tax_year": tax_year,
        "program_id": manifest_prog,
        "scope_type": scope_type,
        "merkle_root_sha256": recomputed["root_hex"],
        "leaf_count": recomputed["leaf_count"],
        "audit_events_verified": chain_cnt if chain_ok else 0,
        "w2_penny_drift": str(penny_drift),
        "tsa_serial_number": tsa_verified_meta.get("serial_number", ""),
        "tsa_gen_time_utc": tsa_verified_meta.get("gen_time_utc", ""),
        "snapshot_verified": snapshot_verified,
        "errors": errors,
    }

"""Upstream — Single-File Zero-Dependency WebCrypto Audit Passport Verifier."""

from __future__ import annotations

import base64
import html
import json
from pathlib import Path
from typing import Any

from .offline_verifier import EXPECTED_CLOSE_ARTIFACT_TYPES

_PASSPORT_JS = r"""
(() => {
  "use strict";
  const encoder = new TextEncoder();
  const decoder = new TextDecoder("utf-8");

  function bytesToHex(buf) {
    const bytes = buf instanceof Uint8Array ? buf : new Uint8Array(buf);
    let out = "";
    for (let i = 0; i < bytes.length; i++) {
      out += bytes[i].toString(16).padStart(2, "0");
    }
    return out;
  }

  function hexToBytes(hex) {
    const clean = String(hex || "").trim();
    const out = new Uint8Array(clean.length / 2);
    for (let i = 0; i < out.length; i++) {
      out[i] = parseInt(clean.slice(i * 2, i * 2 + 2), 16);
    }
    return out;
  }

  function base64ToBytes(b64) {
    if (typeof atob === "function") {
      const bin = atob(b64);
      const out = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
      return out;
    }
    return new Uint8Array(Buffer.from(b64, "base64"));
  }

  function concatBytes(parts) {
    let total = 0;
    for (const p of parts) total += p.length;
    const out = new Uint8Array(total);
    let offset = 0;
    for (const p of parts) {
      out.set(p, offset);
      offset += p.length;
    }
    return out;
  }

  async function sha256Bytes(bytes) {
    const digest = await globalThis.crypto.subtle.digest("SHA-256", bytes);
    return new Uint8Array(digest);
  }

  async function sha256Hex(bytes) {
    return bytesToHex(await sha256Bytes(bytes));
  }

  function toCents(val) {
    const s = String(val ?? "0").trim();
    if (!s) return 0;
    const neg = s.startsWith("-");
    const unsigned = neg ? s.slice(1) : (s.startsWith("+") ? s.slice(1) : s);
    const parts = unsigned.split(".");
    const whole = parseInt(parts[0] || "0", 10) || 0;
    const fracRaw = (parts[1] || "").padEnd(2, "0").slice(0, 2);
    const frac = parseInt(fracRaw, 10) || 0;
    const cents = whole * 100 + frac;
    return neg ? -cents : cents;
  }

  function formatCents(cents) {
    const neg = cents < 0;
    const abs = Math.abs(Math.round(cents));
    const whole = Math.floor(abs / 100);
    const frac = String(abs % 100).padStart(2, "0");
    return `${neg ? "-" : ""}${whole}.${frac}`;
  }

  function jsonEscapeAscii(str) {
    return JSON.stringify(str).replace(/[\u007f-\uffff]/g, (ch) => {
      return "\\u" + ch.charCodeAt(0).toString(16).padStart(4, "0");
    });
  }

  function canonicalJsonString(val, level = 0) {
    if (val === null) return "null";
    if (typeof val === "boolean") return val ? "true" : "false";
    if (typeof val === "number") return Number.isFinite(val) ? String(val) : "null";
    if (typeof val === "string") return jsonEscapeAscii(val);
    if (Array.isArray(val)) {
      if (val.length === 0) return "[]";
      const pad = "  ".repeat(level + 1);
      const endPad = "  ".repeat(level);
      return "[\n" + val.map((item) => pad + canonicalJsonString(item, level + 1)).join(",\n") + "\n" + endPad + "]";
    }
    if (typeof val === "object") {
      const keys = Object.keys(val).sort();
      if (keys.length === 0) return "{}";
      const pad = "  ".repeat(level + 1);
      const endPad = "  ".repeat(level);
      return (
        "{\n" +
        keys.map((k) => `${pad}${jsonEscapeAscii(k)}: ${canonicalJsonString(val[k], level + 1)}`).join(",\n") +
        "\n" +
        endPad +
        "}"
      );
    }
    return jsonEscapeAscii(String(val));
  }

  function canonicalJsonBytes(obj) {
    return encoder.encode(canonicalJsonString(obj, 0) + "\n");
  }

  async function computeMerkleRoot(leafPairs) {
    const ordered = [...leafPairs].sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0));
    if (ordered.length === 0) {
      return await sha256Hex(new Uint8Array(0));
    }
    const zero = new Uint8Array([0x00]);
    const one = new Uint8Array([0x01]);
    let level = [];
    for (const [, raw] of ordered) {
      level.push(await sha256Bytes(concatBytes([zero, raw])));
    }
    while (level.length > 1) {
      const nextLevel = [];
      for (let i = 0; i < level.length; i += 2) {
        if (i + 1 < level.length) {
          nextLevel.push(await sha256Bytes(concatBytes([one, level[i], level[i + 1]])));
        } else {
          nextLevel.push(level[i]);
        }
      }
      level = nextLevel;
    }
    return bytesToHex(level[0]);
  }

  async function verifyAuditChain(events) {
    let expectedPrev = "GENESIS";
    let expectedSeq = 1;
    for (const ev of events) {
      const seqId = Number(ev.seq_id);
      if (seqId !== expectedSeq) {
        return { ok: false, count: 0, error: `Non-sequential audit seq_id ${seqId} != ${expectedSeq}` };
      }
      expectedSeq += 1;
      if (String(ev.prev_hash) !== expectedPrev) {
        return { ok: false, count: 0, error: `Broken prev_hash chain at seq_id=${seqId}` };
      }
      const pSha = await sha256Hex(encoder.encode(String(ev.payload_json)));
      if (pSha !== String(ev.payload_sha256)) {
        return { ok: false, count: 0, error: `Audit payload SHA-256 mismatch at seq_id=${seqId}` };
      }
      const raw = `${ev.prev_hash}|${ev.timestamp_utc}|${ev.actor_user_id}|${ev.actor_role}|${ev.action}|${ev.target_id}|${ev.payload_sha256}`;
      const expectedEntry = await sha256Hex(encoder.encode(raw));
      if (expectedEntry !== String(ev.entry_hash)) {
        return { ok: false, count: 0, error: `Audit entry_hash mismatch at seq_id=${seqId}` };
      }
      expectedPrev = String(ev.entry_hash);
    }
    return { ok: true, count: events.length, error: "" };
  }

  function bytesContainSubseq(haystack, needle) {
    if (!haystack || !needle || needle.length === 0 || haystack.length < needle.length) return false;
    outer: for (let i = 0; i <= haystack.length - needle.length; i++) {
      for (let j = 0; j < needle.length; j++) {
        if (haystack[i + j] !== needle[j]) continue outer;
      }
      return true;
    }
    return false;
  }

  async function verifyBundle(fileMapBytes, expectedArtifactTypes) {
    const errors = [];
    const reqTypes = expectedArtifactTypes || ["gusto_csv", "adp_csv", "rippling_csv", "gl_csv", "plan_pdf"];
    const requiredFiles = [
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
    ];
    for (const rel of requiredFiles) {
      if (!(fileMapBytes[rel] instanceof Uint8Array)) {
        errors.push(`Missing required bundle file: ${rel}`);
      }
    }
    if (errors.length > 0) {
      return { verified: false, errors };
    }

    const parseJson = (rel) => JSON.parse(decoder.decode(fileMapBytes[rel]));
    const manifest = parseJson("bundle_manifest.json");
    const merkleDoc = parseJson("merkle_proof.json");
    const anchorMeta = parseJson("rfc3161_anchor.json");
    const auditEvents = parseJson("audit_events.json");
    const closes = parseJson("period_closes.json");
    const lineItems = parseJson("period_line_items.json");
    const w2Summary = parseJson("w2_summary.json");
    const quarterly941 = parseJson("quarterly_941.json");
    const taxYear = Number(manifest.tax_year);
    const fileHashes = manifest.file_sha256 || {};

    // 1. Verify every manifested file SHA-256
    const rawByRel = { "bundle_manifest.json": fileMapBytes["bundle_manifest.json"] };
    const sizeByRel = {};
    let fileChecksPassed = 0;
    for (const rel of Object.keys(fileHashes).sort()) {
      const raw = fileMapBytes[rel];
      if (!(raw instanceof Uint8Array)) {
        errors.push(`Manifested file missing: ${rel}`);
        continue;
      }
      rawByRel[rel] = raw;
      sizeByRel[rel] = raw.length;
      const actualSha = await sha256Hex(raw);
      if (actualSha !== String(fileHashes[rel])) {
        errors.push(`SHA-256 mismatch for ${rel}: actual=${actualSha} != manifest=${fileHashes[rel]}`);
      } else {
        fileChecksPassed += 1;
      }
    }

    // 2. Verify expected_inventory.json completeness if present
    let completenessStatus = "legacy_no_inventory";
    if (fileMapBytes["expected_inventory.json"] || "expected_inventory.json" in fileHashes) {
      if (!fileMapBytes["expected_inventory.json"] || !("expected_inventory.json" in fileHashes)) {
        errors.push("expected_inventory.json missing or unmanifested");
        completenessStatus = "incomplete";
      } else {
        const inv = parseJson("expected_inventory.json");
        let invOk = true;
        const invPeriods = (inv.sealed_periods || []).map(String);
        const byPer = {};
        for (const p of invPeriods) byPer[p] = new Set();
        for (const item of inv.expected_artifacts || []) {
          const pYm = String(item.period_ym || "");
          const relP = String(item.rel_path || "");
          if (!byPer[pYm]) byPer[pYm] = new Set();
          byPer[pYm].add(String(item.artifact_type || ""));
          if (!(relP in fileHashes)) {
            errors.push(`Inventory artifact missing from manifest: ${relP}`);
            invOk = false;
          } else if (String(fileHashes[relP]) !== String(item.sha256 || "")) {
            errors.push(`Inventory SHA-256 mismatch for ${relP}`);
            invOk = false;
          } else if (sizeByRel[relP] !== Number(item.byte_size)) {
            errors.push(`Inventory byte_size mismatch for ${relP}`);
            invOk = false;
          }
        }
        for (const pYm of invPeriods) {
          for (const rt of reqTypes) {
            if (!byPer[pYm] || !byPer[pYm].has(rt)) {
              errors.push(`Missing expected artifact type '${rt}' for period ${pYm}`);
              invOk = false;
            }
          }
        }
        completenessStatus = invOk ? "complete" : "incomplete";
      }
    }

    // 3. Audit events hash chain
    const auditRes = await verifyAuditChain(auditEvents);
    if (!auditRes.ok) errors.push(auditRes.error);

    // 4. Recompute RFC 6962 Merkle root in browser WebCrypto
    const leaves = [];
    for (const rel of Object.keys(rawByRel).sort()) {
      leaves.push([rel, rawByRel[rel]]);
    }
    for (const ev of auditEvents) {
      const k = `audit_event:${String(Number(ev.seq_id)).padStart(8, "0")}`;
      leaves.push([k, canonicalJsonBytes(ev)]);
    }
    const recomputedRoot = await computeMerkleRoot(leaves);
    const storedRoot = String(merkleDoc.root_hex || "");
    const merkleRootMatch = recomputedRoot === storedRoot && storedRoot === String(anchorMeta.merkle_root_sha256 || "");
    if (recomputedRoot !== storedRoot) {
      errors.push(`Merkle root mismatch: recomputed=${recomputedRoot} != stored=${storedRoot}`);
    }
    if (anchorMeta.merkle_root_sha256 && recomputedRoot !== String(anchorMeta.merkle_root_sha256)) {
      errors.push(`RFC 3161 anchor root mismatch: recomputed=${recomputedRoot} != anchor=${anchorMeta.merkle_root_sha256}`);
    }

    // 5. Offline W-2 / Form 941 / Close Penny Tie-Out (exact integer cents)
    const closesYr = closes.filter((c) => Number(c.tax_year) === taxYear);
    if (closesYr.length === 0) errors.push(`No sealed period closes found for tax_year=${taxYear}`);
    const closePeriods = new Set(closesYr.map((c) => String(c.period_ym)));
    const liByPeriod = {};
    const liTfEmp = {};
    const liTxEmp = {};
    for (const li of lineItems) {
      const pYm = String(li.period_ym);
      if (!closePeriods.has(pYm)) errors.push(`Out-of-scope line item period ${pYm}`);
      if (!liByPeriod[pYm]) liByPeriod[pYm] = [];
      liByPeriod[pYm].push(li);
      const eid = String(li.employee_id);
      liTfEmp[eid] = (liTfEmp[eid] || 0) + toCents(li.tax_free_reimbursement);
      liTxEmp[eid] = (liTxEmp[eid] || 0) + toCents(li.taxable_high_mileage_wages) + toCents(li.taxable_noncompliant_excess);
    }
    for (const cl of closesYr) {
      const pYm = String(cl.period_ym);
      const rows = liByPeriod[pYm] || [];
      const tf = rows.reduce((acc, r) => acc + toCents(r.tax_free_reimbursement), 0);
      const tx = rows.reduce((acc, r) => acc + toCents(r.taxable_high_mileage_wages) + toCents(r.taxable_noncompliant_excess), 0);
      const tu = rows.reduce((acc, r) => acc + toCents(r.ca_2802_true_up), 0);
      if (tf !== toCents(cl.total_tax_free)) errors.push(`${pYm}: tax_free drift`);
      if (tx !== toCents(cl.total_taxable_wages)) errors.push(`${pYm}: taxable drift`);
      if (tu !== toCents(cl.total_true_up)) errors.push(`${pYm}: true_up drift`);
    }
    const w2ByEmp = {};
    let totalW2Cents = 0;
    let totalW2TxCents = 0;
    for (const w of w2Summary) {
      w2ByEmp[String(w.employee_id)] = w;
      totalW2Cents += toCents(w.annual_nontaxable_reimbursement) + toCents(w.w2_box_1_3_5_taxable);
      totalW2TxCents += toCents(w.w2_box_1_3_5_taxable);
    }
    let totalLiCents = 0;
    const allEmps = new Set([...Object.keys(liTfEmp), ...Object.keys(w2ByEmp)]);
    for (const eid of allEmps) {
      const tfExp = liTfEmp[eid] || 0;
      const txExp = liTxEmp[eid] || 0;
      totalLiCents += tfExp + txExp;
      const w = w2ByEmp[eid];
      if (!w) {
        errors.push(`W-2 summary missing employee ${eid}`);
      } else {
        if (toCents(w.annual_nontaxable_reimbursement) !== tfExp) errors.push(`W-2 nontaxable drift for ${eid}`);
        if (toCents(w.w2_box_1_3_5_taxable) !== txExp) errors.push(`W-2 taxable drift for ${eid}`);
      }
    }
    const totalQTxCents = quarterly941.reduce((acc, q) => acc + toCents(q.total_taxable_wages_941), 0);
    if (totalQTxCents !== totalW2TxCents) errors.push("Form 941 taxable sum != W-2 taxable sum");
    const driftCents = Math.abs(totalW2Cents - totalLiCents);

    // 6. Verify TSR DER contains the recomputed 32-byte Merkle root imprint
    const tsrImprintMatch = bytesContainSubseq(fileMapBytes["anchor.tsr"], hexToBytes(recomputedRoot));
    if (!tsrImprintMatch) {
      errors.push("anchor.tsr DER payload does not contain the recomputed SHA-256 Merkle root imprint");
    }

    return {
      verified: errors.length === 0,
      taxYear,
      programId: String(manifest.program_id || "MAIN"),
      scopeType: String(manifest.scope_type || "single_program"),
      completenessStatus,
      fileChecksPassed,
      merkleRootSha256: recomputedRoot,
      merkleRootMatch,
      leafCount: leaves.length,
      auditChainOk: auditRes.ok,
      auditEventsVerified: auditRes.ok ? auditRes.count : 0,
      pennyDrift: formatCents(driftCents),
      tsrImprintMatch,
      tsaProvider: String(anchorMeta.tsa_provider || ""),
      tsaSerialNumber: String(anchorMeta.serial_number || ""),
      tsaGenTimeUtc: String(anchorMeta.gen_time_utc || ""),
      tsaSubject: String(anchorMeta.tsa_subject || ""),
      tsaCertSha256: String(anchorMeta.tsa_cert_sha256 || ""),
      trustNote: "WebCrypto verifies full file integrity, RFC 6962 Merkle root, hash chain, TSR imprint, and $0.00 W-2 tie-out offline. Run `openfavr verify-bundle --ca-bundle ...` or `openssl ts -verify` for external X.509 CA trust.",
      errors,
    };
  }

  function decodeEmbeddedBundle(payload) {
    const map = {};
    const filesB64 = payload.files_b64 || {};
    for (const rel of Object.keys(filesB64)) {
      map[rel] = base64ToBytes(filesB64[rel]);
    }
    return map;
  }

  globalThis.OpenFAVRPassport = {
    verifyBundle,
    decodeEmbeddedBundle,
    canonicalJsonString,
    computeMerkleRoot,
  };
})();
"""

_PASSPORT_UI_JS = r"""
(() => {
  "use strict";
  function renderReport(report, sourceLabel) {
    const badge = document.getElementById("statusBadge");
    if (badge) {
      badge.textContent = report.verified
        ? `VERIFIED (${sourceLabel}) — 0.00 DRIFT`
        : `FAILED (${sourceLabel}) — ${report.errors.length} ERROR(S)`;
      badge.className = "badge " + (report.verified ? "ok" : "bad");
    }
    const summaryEl = document.getElementById("summaryGrid");
    if (!summaryEl) return;
    summaryEl.textContent = "";
    const rows = [
      ["Verification Status", report.verified ? "PASSED" : "FAILED"],
      ["Source Mode", sourceLabel],
      ["Tax Year / Scope", `${report.taxYear ?? ""} | ${report.programId ?? ""} (${report.scopeType ?? ""})`],
      ["Completeness Status", report.completenessStatus || "unknown"],
      ["Manifested Files Verified", String(report.fileChecksPassed ?? 0)],
      ["RFC 6962 Merkle Root", report.merkleRootSha256 || ""],
      ["Merkle Leaves Recomputed", String(report.leafCount ?? 0)],
      ["Audit Hash Chain Events", `${report.auditEventsVerified ?? 0} (${report.auditChainOk ? "INTACT" : "BROKEN"})`],
      ["W-2 / 941 Penny Drift", `$${report.pennyDrift ?? "0.00"}`],
      ["TSA Provider", report.tsaProvider || ""],
      ["TSA Serial Number", report.tsaSerialNumber || ""],
      ["TSA Timestamp (UTC)", report.tsaGenTimeUtc || ""],
      ["TSR Imprint Matches Root", String(Boolean(report.tsrImprintMatch))],
      ["External CA Trust Command", "openfavr verify-bundle <bundle_dir> --ca-bundle /etc/ssl/certs/ca-certificates.crt"],
    ];
    for (const [k, v] of rows) {
      const card = document.createElement("div");
      card.className = "kv";
      const kl = document.createElement("div");
      kl.className = "k";
      kl.textContent = k;
      const vl = document.createElement("div");
      vl.className = "v";
      vl.textContent = v;
      card.appendChild(kl);
      card.appendChild(vl);
      summaryEl.appendChild(card);
    }
    const errEl = document.getElementById("errorsBox");
    if (errEl) {
      errEl.textContent = report.errors && report.errors.length
        ? report.errors.join("\n")
        : report.trustNote || "No integrity errors detected.";
    }
  }

  async function runEmbeddedVerification() {
    const dataNode = document.getElementById("openfavr-passport-data");
    if (!dataNode) return;
    const payload = JSON.parse(dataNode.textContent || "{}");
    const filesMap = globalThis.OpenFAVRPassport.decodeEmbeddedBundle(payload);
    const report = await globalThis.OpenFAVRPassport.verifyBundle(filesMap, payload.expected_artifact_types);
    renderReport(report, "Embedded Self-Proving Bundle");
  }

  if (typeof document !== "undefined") {
    document.addEventListener("DOMContentLoaded", () => {
      runEmbeddedVerification().catch((err) => {
        const errEl = document.getElementById("errorsBox");
        if (errEl) errEl.textContent = String(err);
      });
      const reverifyBtn = document.getElementById("btnReverifyEmbedded");
      if (reverifyBtn) {
        reverifyBtn.addEventListener("click", () => {
          runEmbeddedVerification();
        });
      }
      const folderInput = document.getElementById("folderInput");
      if (folderInput) {
        folderInput.addEventListener("change", async (ev) => {
          const files = Array.from(ev.target.files || []);
          if (!files.length) return;
          const map = {};
          for (const f of files) {
            const relParts = (f.webkitRelativePath || f.name).split("/");
            const rel = relParts.length > 1 ? relParts.slice(1).join("/") : f.name;
            map[rel] = new Uint8Array(await f.arrayBuffer());
          }
          const report = await globalThis.OpenFAVRPassport.verifyBundle(map);
          renderReport(report, `Disk Folder (${files.length} files)`);
        });
      }
    });
  }
})();
"""


def build_audit_passport_html(
    bundle_dir: Path | str,
    *,
    out_path: Path | str | None = None,
) -> Path:
    """Render a zero-dependency single-file WebCrypto audit_passport.html from a sealed audit bundle."""
    root = Path(bundle_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"Bundle directory not found: {root}")

    core_candidates = [
        "bundle_manifest.json",
        "merkle_proof.json",
        "rfc3161_anchor.json",
        "anchor.tsr",
        "anchor.tsq",
        "tsa_cert.pem",
        "audit_events.json",
        "period_closes.json",
        "period_line_items.json",
        "w2_summary.json",
        "quarterly_941.json",
        "expected_inventory.json",
        "documents_manifest.json",
    ]
    files_b64: dict[str, str] = {}
    for rel in core_candidates:
        fp = root / rel
        if fp.is_file():
            files_b64[rel] = base64.b64encode(fp.read_bytes()).decode("ascii")

    manifest_raw = root / "bundle_manifest.json"
    if manifest_raw.is_file():
        manifest = json.loads(manifest_raw.read_text(encoding="utf-8"))
        for rel in sorted(manifest.get("file_sha256", {}).keys()):
            if rel in files_b64:
                continue
            target = (root / rel).resolve()
            if target.is_relative_to(root.resolve()) and target.is_file():
                files_b64[rel] = base64.b64encode(target.read_bytes()).decode("ascii")
    else:
        manifest = {}

    embedded_payload: dict[str, Any] = {
        "schema_version": "openfavr-audit-passport-1.0",
        "tax_year": manifest.get("tax_year", ""),
        "program_id": manifest.get("program_id", ""),
        "expected_artifact_types": list(EXPECTED_CLOSE_ARTIFACT_TYPES),
        "files_b64": files_b64,
    }
    safe_json = json.dumps(embedded_payload, sort_keys=True).replace("</", "<\\/")
    title_text = html.escape(f"OpenFAVR Self-Proving Audit Passport ({manifest.get('anchor_id', root.name)})")

    html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{title_text}</title>
  <style>
    :root {{ --bg:#090d16; --card:#111827; --border:#24324a; --text:#e5edf8; --muted:#93a4c3; --accent:#38bdf8; --ok:#16a34a; --bad:#dc2626; }}
    * {{ box-sizing:border-box; }}
    body {{ margin:0; padding:24px; font-family:Inter,system-ui,sans-serif; background:var(--bg); color:var(--text); }}
    .wrap {{ max-width:980px; margin:0 auto; background:var(--card); border:1px solid var(--border); border-radius:14px; padding:24px; }}
    h1 {{ margin:0 0 8px; font-size:1.35rem; color:var(--accent); }}
    .sub {{ color:var(--muted); font-size:0.9rem; margin-bottom:16px; }}
    .badge {{ display:inline-block; padding:6px 12px; border-radius:999px; font-weight:700; font-size:0.85rem; background:#1e293b; color:var(--text); margin-bottom:16px; }}
    .badge.ok {{ background:rgba(22,163,74,0.2); border:1px solid var(--ok); color:#86efac; }}
    .badge.bad {{ background:rgba(220,38,38,0.2); border:1px solid var(--bad); color:#fca5a5; }}
    .controls {{ display:flex; flex-wrap:wrap; gap:12px; align-items:center; margin-bottom:18px; padding:12px; background:#0b1120; border:1px solid var(--border); border-radius:10px; }}
    button {{ background:var(--accent); color:#06121f; border:0; border-radius:8px; padding:8px 14px; font-weight:700; cursor:pointer; }}
    .grid {{ display:grid; grid-template-columns:repeat(auto-fit, minmax(270px, 1fr)); gap:10px; margin-bottom:16px; }}
    .kv {{ background:#0b1120; border:1px solid var(--border); border-radius:8px; padding:10px; }}
    .k {{ font-size:0.74rem; text-transform:uppercase; color:var(--muted); margin-bottom:4px; }}
    .v {{ font-family:ui-monospace,Consolas,monospace; font-size:0.82rem; word-break:break-all; }}
    pre {{ background:#0b1120; border:1px solid var(--border); border-radius:8px; padding:12px; white-space:pre-wrap; word-break:break-word; font-size:0.82rem; color:var(--muted); }}
    @media print {{ body {{ background:#fff; color:#000; }} .wrap, .kv, pre {{ background:#fff; border-color:#ccc; color:#000; }} .controls {{ display:none; }} }}
  </style>
</head>
<body>
  <div class="wrap">
    <h1>{title_text}</h1>
    <div class="sub">Zero-dependency WebCrypto offline verifier — recomputes SHA-256 digests, audit hash chain, RFC 6962 Merkle root, RFC 3161 TSR imprint, and $0.00 W-2/941 tie-out inside any browser with zero network calls.</div>
    <div id="statusBadge" class="badge">Verifying via WebCrypto...</div>
    <div class="controls">
      <button id="btnReverifyEmbedded" type="button">Re-verify Embedded Bundle</button>
      <label for="folderInput" style="font-size:0.85rem;color:var(--muted);">Or verify a bundle directory from disk: <input type="file" id="folderInput" webkitdirectory multiple /></label>
    </div>
    <div id="summaryGrid" class="grid"></div>
    <pre id="errorsBox">Running SHA-256 / Merkle / W-2 checks...</pre>
  </div>
  <script id="openfavr-passport-data" type="application/json">{safe_json}</script>
  <script id="openfavr-passport-verifier">{_PASSPORT_JS}</script>
  <script id="openfavr-passport-ui">{_PASSPORT_UI_JS}</script>
</body>
</html>
"""
    dest = Path(out_path) if out_path is not None else (root / "audit_passport.html")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(html_doc, encoding="utf-8")
    return dest

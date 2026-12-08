"""Outside Judge 16: Independent verification of Milestones M3 & M4 (Excel .xlsx, Vision OCR, Playbooks, Docs)."""

from __future__ import annotations

import io
import json
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pymupdf

from .data_loader import DEFAULT_SNAPSHOT_DIR, SnapshotStore
from .dec_page_parser import compute_vin_with_check_digit, parse_insurance_dec_page_pdf
from .playbooks import list_playbook_checklists, list_playbooks, load_playbook
from .vision_ocr import VisionConfig, VisionOcrExtractor
from .web import XrayAnalyzeRequest, api_list_playbooks, api_xray_workbook_xlsx, app
from .xray import export_xray_cutover_pack, run_shadow_xray


SAMPLE_XRAY_CSV = """employee_id,name,city,state,zip_code,hire_date,annual_miles,current_monthly_allowance
EMP01,Alice Park,San Francisco,CA,94107,2026-01-01,15000,450.00
EMP02,Carlos Diaz,Los Angeles,CA,90012,2026-01-01,16000,450.00
EMP03,Jenna Cole,Dallas,TX,75201,2026-01-01,18000,950.00
EMP04,Brian Hall,Denver,CO,80202,2026-01-01,15000,950.00
EMP05,Nadia Patel,Chicago,IL,60607,2026-01-01,14000,950.00
EMP06,Sean Brooks,Miami,FL,33131,2026-01-01,17000,950.00
"""


def _make_blank_image_only_pdf() -> bytes:
    """Create a valid PDF containing vector graphics only (zero extractable text)."""
    doc = pymupdf.open()
    page = doc.new_page()
    page.draw_rect(pymupdf.Rect(50, 50, 500, 700), color=(0, 0, 0), width=1.5)
    raw = doc.tobytes()
    doc.close()
    return raw


def _inspect_xlsx_bytes(raw_bytes: bytes) -> dict[str, Any]:
    with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
        names = set(zf.namelist())
        for member in names:
            if member.endswith(".xml") or member.endswith(".rels"):
                ET.fromstring(zf.read(member))

        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        sheet_names = [el.attrib["name"] for el in wb_root.findall(".//s:sheet", ns)]

        formulas: list[str] = []
        for idx in range(1, len(sheet_names) + 1):
            ws_root = ET.fromstring(zf.read(f"xl/worksheets/sheet{idx}.xml"))
            for f_el in ws_root.findall(".//s:f", ns):
                if f_el.text:
                    formulas.append(f_el.text)

    return {"files": sorted(names), "sheet_names": sheet_names, "formulas": formulas}


def run_m3_m4_judge(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Run Outside Judge 16 checks for M3 & M4 deliverables."""
    root = Path(repo_root) if repo_root else Path(__file__).resolve().parents[2]
    store = SnapshotStore(DEFAULT_SNAPSHOT_DIR)
    checks: dict[str, dict[str, Any]] = {}

    # Judge 16A: Formula-bearing CFO Excel Workbook (.xlsx) + Web API
    with tempfile.TemporaryDirectory(prefix="openfavr_judge16_xlsx_") as tmp:
        out_dir = Path(tmp) / "cutover"
        report = run_shadow_xray(SAMPLE_XRAY_CSV, mode="flat_allowance", store=store)
        exported = export_xray_cutover_pack(report, store=store, output_dir=out_dir)
        xlsx_path = Path(exported["cfo_financial_model_xlsx"])
        disk_info = _inspect_xlsx_bytes(xlsx_path.read_bytes())

        web_resp = api_xray_workbook_xlsx(
            XrayAnalyzeRequest(mode="flat_allowance", csv_text=SAMPLE_XRAY_CSV)
        )
        web_bytes = bytes(web_resp.body)
        web_info = _inspect_xlsx_bytes(web_bytes)

        expected_sheets = [
            "Executive Summary",
            "4-Way Comparison",
            "Driver Schedule",
            "CA 2802 Reserve",
            "Assumptions",
        ]
        all_formulas = " | ".join(disk_info["formulas"])
        passed_16a = (
            xlsx_path.exists()
            and disk_info["sheet_names"] == expected_sheets
            and web_info["sheet_names"] == expected_sheets
            and web_bytes.startswith(b"PK\x03\x04")
            and "SUM(" in all_formulas
            and "'Driver Schedule'!" in all_formulas
            and "Assumptions!" in all_formulas
            and "MAX(0," in all_formulas
            and len(disk_info["formulas"]) >= 25
        )
        checks["judge_16a_excel_workbook"] = {
            "passed": passed_16a,
            "sheet_names": disk_info["sheet_names"],
            "formula_count": len(disk_info["formulas"]),
            "paga_flag_count": len(report["paga_red_flags"]),
            "web_content_type": web_resp.media_type,
        }

    # Judge 16B: Local Ollama & BYOK Vision OCR Adapter
    blank_pdf = _make_blank_image_only_pdf()
    no_ocr = parse_insurance_dec_page_pdf(blank_pdf, as_of_date=date(2026, 5, 1))
    valid_vin = compute_vin_with_check_digit("1HGBH41J0MN109186")
    ocr_dec_text = (
        "Carrier: Progressive Insurance\n"
        "Policy Number: POL-2026-99182\n"
        "Named Insured: Alice Park\n"
        "Effective Date: 2026-01-01\n"
        "Expiration Date: 2026-12-31\n"
        f"VIN: {valid_vin}\n"
        "Bodily Injury: $100,000/$300,000\n"
        "Property Damage: $50,000\n"
        "Comprehensive Deductible: $500\n"
        "Collision Deductible: $500\n"
    )

    seen_endpoints: list[str] = []

    def _mock_post(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        seen_endpoints.append(url)
        if "/api/chat" in url:
            if "images" in payload["messages"][0]:
                # Differentiate receipt vs dec page prompt cleanly
                prompt = str(payload["messages"][0]["content"])
                if "receipt" in prompt.lower():
                    txt = json.dumps(
                        {
                            "vendor": "Big O Tires SF",
                            "receipt_date": "2026-05-10",
                            "total_amount": "$482.50",
                            "category": "tires",
                            "confidence": 0.94,
                        }
                    )
                    return {"message": {"content": txt}}
            return {"message": {"content": ocr_dec_text}}
        if "generativelanguage.googleapis.com" in url:
            return {"candidates": [{"content": {"parts": [{"text": ocr_dec_text}]}}]}
        if "api.openai.com" in url:
            return {"choices": [{"message": {"content": ocr_dec_text}}]}
        if "api.anthropic.com" in url:
            return {"content": [{"text": ocr_dec_text}]}
        raise AssertionError(f"Unexpected endpoint: {url}")

    provider_results: dict[str, bool] = {}
    for prov, key in (
        ("ollama", ""),
        ("gemini", "test-gem-key"),
        ("openai", "test-oai-key"),
        ("anthropic", "test-ant-key"),
    ):
        ext = VisionOcrExtractor(
            VisionConfig(provider=prov, model="test-model", api_key=key),  # type: ignore[arg-type]
            http_post=_mock_post,
        )
        parsed_dec = parse_insurance_dec_page_pdf(
            blank_pdf,
            required_limits="100/300/50",
            as_of_date=date(2026, 5, 1),
            ocr_callback=ext.extract_dec_page_text,
        )
        provider_results[prov] = (
            parsed_dec.vin == valid_vin
            and parsed_dec.vin_valid
            and parsed_dec.meets_program_limits
            and parsed_dec.limits_str == "100/300/50"
            and parsed_dec.policy_active_as_of
        )

    ollama_ext = VisionOcrExtractor(
        VisionConfig(provider="ollama", model="llama3.2-vision"),
        http_post=_mock_post,
    )
    receipt_ok = ollama_ext.extract_receipt_fields(blank_pdf)

    low_conf_ext = VisionOcrExtractor(
        VisionConfig(provider="ollama", model="llama3.2-vision"),
        http_post=lambda u, h, p, t: {
            "message": {
                "content": json.dumps(
                    {
                        "vendor": "Blurry Garage",
                        "receipt_date": "2026-05-10",
                        "total_amount": "195.00",
                        "category": "maintenance_or_repair",
                        "confidence": 0.52,
                    }
                )
            }
        },
    )
    receipt_low = low_conf_ext.extract_receipt_fields(blank_pdf)

    passed_16b = (
        no_ocr.needs_human_review
        and all(provider_results.values())
        and len(seen_endpoints) >= 4
        and receipt_ok.total_amount == Decimal("482.50")
        and receipt_ok.needs_human_review is False
        and receipt_low.needs_human_review is True
    )
    checks["judge_16b_vision_ocr"] = {
        "passed": passed_16b,
        "providers_passed": provider_results,
        "receipt_amount": str(receipt_ok.total_amount),
        "low_confidence_gated": receipt_low.needs_human_review,
    }

    # Judge 16C: Shareable Fleet Policy Playbooks & API
    pb_list = list_playbooks(root / "playbooks")
    pb_ids = {p["id"] for p in pb_list}
    checklists = list_playbook_checklists(root / "playbooks")
    loaded_ok: dict[str, bool] = {}
    for pid in (
        "ca_strict_2802_fleet",
        "national_field_sales_suv",
        "field_service_pickup",
        "ev_transition_fleet",
    ):
        loaded = load_playbook(pid, store=store, playbooks_dir=root / "playbooks")
        loaded_ok[pid] = bool(loaded.get("irs_cost_cap_compliant"))

    web_pb = api_list_playbooks()
    passed_16c = (
        len(pb_list) >= 4
        and {"ca_strict_2802_fleet", "national_field_sales_suv", "field_service_pickup", "ev_transition_fleet"}.issubset(pb_ids)
        and "irs_audit_response_checklist.md" in checklists
        and all(loaded_ok.values())
        and len(web_pb["playbooks"]) >= 4
    )
    checks["judge_16c_playbooks"] = {
        "passed": passed_16c,
        "playbook_ids": sorted(pb_ids),
        "checklists": checklists,
        "irs_cap_verified": loaded_ok,
    }

    # Judge 16D: Public Landing Page, CFO Playbook, VERSION, .gitignore & OpenAPI
    index_html = (root / "docs" / "index.html").read_text(encoding="utf-8")
    cfo_playbook = (root / "docs" / "cfo_playbook.md").read_text(encoding="utf-8")
    gitignore = (root / ".gitignore").read_text(encoding="utf-8")
    version_str = (root / "VERSION").read_text(encoding="utf-8").strip()
    openapi_paths = set(app.openapi().get("paths", {}).keys())

    passed_16d = (
        "OpenFAVR" in index_html
        and ".xlsx" in index_html
        and "Ollama" in index_html
        and "Week 1" in cfo_playbook
        and "Week 4" in cfo_playbook
        and "data/raw_filings/" in gitignore
        and len(version_str.split(".")) == 3
        and all(part.isdigit() for part in version_str.split("."))
        and "/api/xray/workbook.xlsx" in openapi_paths
        and "/api/playbooks" in openapi_paths
    )
    checks["judge_16d_docs_and_release_prep"] = {
        "passed": passed_16d,
        "version": version_str,
        "openapi_m3_m4_routes": ["/api/xray/workbook.xlsx" in openapi_paths, "/api/playbooks" in openapi_paths],
    }

    return {
        "all_passed": all(c["passed"] for c in checks.values()),
        "checks": checks,
    }

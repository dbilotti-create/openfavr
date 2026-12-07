"""Optional BYOK & 100% local Ollama Vision OCR extractor for scanned Dec Pages & receipts.

All statutory, IRS, and CA § 2802 math remains 100% deterministic Python Decimal.
Vision OCR is strictly an extraction adapter whose output flows directly into
OpenFAVR's ISO-3779 VIN check-digit, policy limit parser, and human review queue.
"""

from __future__ import annotations

import base64
import json
import os
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Literal

import httpx
import pymupdf
from pydantic import BaseModel

from .models import q_cent


VisionProvider = Literal["ollama", "gemini", "openai", "anthropic"]
DEFAULT_VISION_MODELS: dict[str, str] = {
    "ollama": "llama3.2-vision",
    "gemini": "gemini-2.5-flash",
    "openai": "gpt-4o-mini",
    "anthropic": "claude-3-5-sonnet-latest",
}

HttpPostFn = Callable[[str, dict[str, str], dict[str, Any], float], dict[str, Any]]

DEC_PAGE_PROMPT = """Transcribe this auto insurance declarations page into plain key-value text lines.
Use exact labels so our deterministic compliance parser can verify limits and VIN:
Carrier: <carrier name>
Policy Number: <policy number>
Named Insured: <driver full name>
Effective Date: <YYYY-MM-DD>
Expiration Date: <YYYY-MM-DD>
VIN: <17-character VIN>
Bodily Injury: <e.g. $100,000/$300,000>
Property Damage: <e.g. $50,000>
Comprehensive Deductible: <dollar amount or N/A>
Collision Deductible: <dollar amount or N/A>
Return only the transcribed lines."""

RECEIPT_PROMPT = """Extract fields from this vehicle maintenance, tire, fuel, or repair receipt as JSON only:
{"vendor": "...", "receipt_date": "YYYY-MM-DD", "total_amount": "0.00", "category": "maintenance_or_repair", "confidence": 0.95}
Do not include markdown or explanations."""


class VisionConfig(BaseModel):
    """Configuration for optional Ollama (local) or BYOK cloud Vision OCR."""

    provider: VisionProvider
    model: str
    api_key: str = ""
    ollama_url: str = "http://localhost:11434"
    timeout_seconds: float = 45.0

    @classmethod
    def from_env(cls) -> VisionConfig | None:
        raw_provider = os.getenv("OPENFAVR_VISION_PROVIDER", "").strip().lower()
        if not raw_provider:
            return None
        if raw_provider not in DEFAULT_VISION_MODELS:
            raise ValueError(f"Unsupported OPENFAVR_VISION_PROVIDER: {raw_provider!r}")

        model = os.getenv("OPENFAVR_VISION_MODEL", "").strip() or DEFAULT_VISION_MODELS[raw_provider]
        ollama_url = os.getenv("OPENFAVR_OLLAMA_URL", "http://localhost:11434").strip().rstrip("/")

        api_key = os.getenv("OPENFAVR_VISION_API_KEY", "").strip()
        if not api_key:
            fallback_env = {
                "gemini": "GEMINI_API_KEY",
                "openai": "OPENAI_API_KEY",
                "anthropic": "ANTHROPIC_API_KEY",
            }.get(raw_provider)
            if fallback_env:
                api_key = os.getenv(fallback_env, "").strip()

        return cls(
            provider=raw_provider,  # type: ignore[arg-type]
            model=model,
            api_key=api_key,
            ollama_url=ollama_url,
        )


class ReceiptExtraction(BaseModel):
    """Structured vehicle expense receipt extraction (always gated by review checks)."""

    vendor: str = ""
    receipt_date: str = ""
    total_amount: Decimal = Decimal("0.00")
    category: str = "maintenance_or_repair"
    confidence: float = 0.0
    needs_human_review: bool = True
    raw_response: str = ""
    provider: str = ""


def document_bytes_to_png_b64(file_bytes: bytes) -> str:
    """Render page 1 of a PDF to 150 DPI PNG (via PyMuPDF) or pass raw PNG/JPEG bytes."""
    if file_bytes.lstrip().startswith(b"%PDF"):
        doc = pymupdf.open(stream=file_bytes, filetype="pdf")
        try:
            if doc.page_count < 1:
                raise ValueError("PDF contains zero pages")
            pix = doc[0].get_pixmap(dpi=150)
            png_bytes = pix.tobytes("png")
        finally:
            doc.close()
        return base64.b64encode(png_bytes).decode("ascii")
    return base64.b64encode(file_bytes).decode("ascii")


def _default_http_post(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    resp = httpx.post(url, headers=headers, json=payload, timeout=timeout)
    resp.raise_for_status()
    return dict(resp.json())


def _strip_json_fences(raw_text: str) -> str:
    cleaned = raw_text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", cleaned, re.DOTALL | re.IGNORECASE)
    return m.group(1).strip() if m else cleaned


class VisionOcrExtractor:
    """Multi-provider Vision OCR adapter (local Ollama or BYOK Gemini/OpenAI/Anthropic)."""

    def __init__(self, config: VisionConfig, http_post: HttpPostFn | None = None) -> None:
        self.config = config
        self._http_post: HttpPostFn = http_post or _default_http_post

    @classmethod
    def from_env(cls) -> VisionOcrExtractor | None:
        cfg = VisionConfig.from_env()
        return cls(cfg) if cfg is not None else None

    def _call_vision(self, prompt: str, image_b64: str) -> str:
        p = self.config.provider
        if p == "ollama":
            url = f"{self.config.ollama_url.rstrip('/')}/api/chat"
            data = self._http_post(
                url,
                {"Content-Type": "application/json"},
                {
                    "model": self.config.model,
                    "stream": False,
                    "messages": [{"role": "user", "content": prompt, "images": [image_b64]}],
                },
                self.config.timeout_seconds,
            )
            return str(data.get("message", {}).get("content", "")).strip()

        if p == "gemini":
            if not self.config.api_key:
                raise ValueError("Gemini Vision OCR requires OPENFAVR_VISION_API_KEY or GEMINI_API_KEY")
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{self.config.model}:generateContent?key={self.config.api_key}"
            )
            data = self._http_post(
                url,
                {"Content-Type": "application/json"},
                {
                    "contents": [
                        {
                            "parts": [
                                {"text": prompt},
                                {"inline_data": {"mime_type": "image/png", "data": image_b64}},
                            ]
                        }
                    ]
                },
                self.config.timeout_seconds,
            )
            candidates = data.get("candidates", [])
            if not candidates:
                return ""
            parts = candidates[0].get("content", {}).get("parts", [])
            return "\n".join(str(part.get("text", "")) for part in parts).strip()

        if p == "openai":
            if not self.config.api_key:
                raise ValueError("OpenAI Vision OCR requires OPENFAVR_VISION_API_KEY or OPENAI_API_KEY")
            data = self._http_post(
                "https://api.openai.com/v1/chat/completions",
                {
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.config.api_key}",
                },
                {
                    "model": self.config.model,
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": prompt},
                                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{image_b64}"}},
                            ],
                        }
                    ],
                },
                self.config.timeout_seconds,
            )
            choices = data.get("choices", [])
            if not choices:
                return ""
            return str(choices[0].get("message", {}).get("content", "")).strip()

        # Anthropic Messages API
        if not self.config.api_key:
            raise ValueError("Anthropic Vision OCR requires OPENFAVR_VISION_API_KEY or ANTHROPIC_API_KEY")
        data = self._http_post(
            "https://api.anthropic.com/v1/messages",
            {
                "Content-Type": "application/json",
                "x-api-key": self.config.api_key,
                "anthropic-version": "2023-06-01",
            },
            {
                "model": self.config.model,
                "max_tokens": 1024,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image",
                                "source": {"type": "base64", "media_type": "image/png", "data": image_b64},
                            },
                            {"type": "text", "text": prompt},
                        ],
                    }
                ],
            },
            self.config.timeout_seconds,
        )
        content_blocks = data.get("content", [])
        return "\n".join(str(b.get("text", "")) for b in content_blocks if isinstance(b, dict)).strip()

    def extract_dec_page_text(self, pdf_or_image_bytes: bytes) -> str:
        """OCR hook compatible with parse_insurance_dec_page_pdf(..., ocr_callback=...)."""
        image_b64 = document_bytes_to_png_b64(pdf_or_image_bytes)
        return self._call_vision(DEC_PAGE_PROMPT, image_b64)

    def extract_receipt_fields(self, file_bytes: bytes) -> ReceiptExtraction:
        """Extract vendor, date, and Decimal total from a CA §2802 expense receipt."""
        image_b64 = document_bytes_to_png_b64(file_bytes)
        raw_resp = self._call_vision(RECEIPT_PROMPT, image_b64)
        cleaned = _strip_json_fences(raw_resp)
        try:
            parsed = json.loads(cleaned)
            if not isinstance(parsed, dict):
                parsed = {}
        except json.JSONDecodeError:
            return ReceiptExtraction(raw_response=raw_resp, provider=self.config.provider, needs_human_review=True)

        vendor = str(parsed.get("vendor", "")).strip()
        receipt_date = str(parsed.get("receipt_date", "")).strip()
        category = str(parsed.get("category", "maintenance_or_repair")).strip() or "maintenance_or_repair"
        raw_amt = str(parsed.get("total_amount", "0.00")).replace("$", "").replace(",", "").strip()
        try:
            amount = q_cent(Decimal(raw_amt))
        except (InvalidOperation, ValueError):
            amount = Decimal("0.00")

        try:
            confidence = max(0.0, min(1.0, float(parsed.get("confidence", 0.0))))
        except (TypeError, ValueError):
            confidence = 0.0

        needs_review = (amount <= Decimal("0.00")) or (confidence < 0.85) or (not vendor) or (not receipt_date)
        return ReceiptExtraction(
            vendor=vendor,
            receipt_date=receipt_date,
            total_amount=amount,
            category=category,
            confidence=confidence,
            needs_human_review=needs_review,
            raw_response=raw_resp,
            provider=self.config.provider,
        )

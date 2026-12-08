"""Insurance Declarations Page PDF parser and ISO-3779 VIN check-digit validator."""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Callable

import pymupdf
from pydantic import BaseModel, Field

from .models import q_cent


VIN_TRANSLITERATION: dict[str, int] = {
    **{str(d): d for d in range(10)},
    "A": 1, "B": 2, "C": 3, "D": 4, "E": 5, "F": 6, "G": 7, "H": 8,
    "J": 1, "K": 2, "L": 3, "M": 4, "N": 5, "P": 7, "R": 9,
    "S": 2, "T": 3, "U": 4, "V": 5, "W": 6, "X": 7, "Y": 8, "Z": 9,
}
VIN_WEIGHTS = [8, 7, 6, 5, 4, 3, 2, 10, 0, 9, 8, 7, 6, 5, 4, 3, 2]


def validate_vin_check_digit(vin: str) -> bool:
    """Validate 17-char North American VIN format and ISO-3779 mod-11 check digit."""
    cleaned = vin.strip().upper()
    if len(cleaned) != 17:
        return False
    if any(ch in {"I", "O", "Q"} for ch in cleaned):
        return False
    if not all(ch in VIN_TRANSLITERATION for ch in cleaned):
        return False
    total = sum(VIN_TRANSLITERATION[ch] * w for ch, w in zip(cleaned, VIN_WEIGHTS))
    rem = total % 11
    expected = "X" if rem == 10 else str(rem)
    return cleaned[8] == expected


def compute_vin_with_check_digit(vin_template: str) -> str:
    """Compute a valid check digit at position 9 for a 17-character VIN string."""
    cleaned = list(vin_template.strip().upper())
    if len(cleaned) != 17:
        raise ValueError("VIN template must be 17 characters")
    cleaned[8] = "0"
    total = sum(VIN_TRANSLITERATION[ch] * w for ch, w in zip(cleaned, VIN_WEIGHTS))
    rem = total % 11
    cleaned[8] = "X" if rem == 10 else str(rem)
    return "".join(cleaned)


class DecPageExtraction(BaseModel):
    """Structured extraction result from an employee's insurance declarations page PDF."""

    document_sha256: str
    carrier_name: str = ""
    policy_number: str = ""
    named_insured: str = ""
    vin: str = ""
    vin_valid: bool = False
    vin_matches: bool = True
    policy_effective_date: date | None = None
    policy_expiration_date: date | None = None
    bi_per_person: int = 0
    bi_per_accident: int = 0
    pd_per_accident: int = 0
    limits_str: str = ""
    comp_deductible: int | None = None
    coll_deductible: int | None = None
    has_full_coverage: bool = False
    meets_program_limits: bool = False
    policy_active_as_of: bool = False
    confidence: float = 0.0
    needs_human_review: bool = True
    issues: list[str] = Field(default_factory=list)
    reported_premium: Decimal | None = None
    policy_term_months: int | None = None
    annualized_premium: Decimal | None = None


def _parse_date_token(raw: str) -> date | None:
    txt = raw.strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m-%d-%Y"):
        try:
            return datetime.strptime(txt, fmt).date()
        except ValueError:
            continue
    return None


def _parse_required_limits(required_limits: str) -> tuple[int, int, int]:
    parts = [int(p) for p in re.findall(r"\d+", required_limits)]
    if len(parts) != 3:
        raise ValueError(f"Invalid required_limits format: {required_limits}")
    # Convert shorthand like 100/300/50 -> 100000/300000/50000
    return tuple(p * 1000 if p < 1000 else p for p in parts)  # type: ignore[return-value]


def _normalize_limit_value(raw_num: str) -> int:
    val = int(raw_num.replace(",", ""))
    return val * 1000 if val < 1000 else val


def parse_insurance_dec_page_pdf(
    pdf_source: Path | str | bytes,
    required_limits: str = "100/300/50",
    as_of_date: date | None = None,
    ocr_callback: Callable[[bytes], str] | None = None,
    expected_vin: str | None = None,
) -> DecPageExtraction:
    """Extract policy dates, VIN, liability limits, and deductibles from a real PDF via PyMuPDF."""
    if isinstance(pdf_source, bytes):
        raw_bytes = pdf_source
        doc = pymupdf.open(stream=raw_bytes, filetype="pdf")
    else:
        p = Path(pdf_source)
        raw_bytes = p.read_bytes()
        doc = pymupdf.open(str(p))

    try:
        full_text = "\n".join(page.get_text("text") for page in doc)
    finally:
        doc.close()

    doc_sha = hashlib.sha256(raw_bytes).hexdigest()
    ref_date = as_of_date or date.today()
    issues: list[str] = []

    if len(full_text.strip()) < 40:
        if ocr_callback is not None:
            full_text = ocr_callback(raw_bytes)
        else:
            issues.append("Scanned/image-only PDF requires human review or OCR")

    def _search(pattern: str) -> str:
        m = re.search(pattern, full_text, re.IGNORECASE | re.MULTILINE)
        return m.group(1).strip() if m else ""

    carrier_name = _search(r"(?:Carrier|Insurer|Company)\s*:\s*(.+)")
    policy_number = _search(r"(?:Policy\s*(?:Number|No\.?|#))\s*:\s*([A-Z0-9\-]+)")
    named_insured = _search(r"(?:Named\s*Insured|Insured)\s*:\s*(.+)")

    # Dates
    eff_raw = _search(r"(?:Effective\s*Date|Policy\s*Effective)\s*:\s*([0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{1,2}/[0-9]{1,2}/[0-9]{4})")
    exp_raw = _search(r"(?:Expiration\s*Date|Policy\s*Expiration)\s*:\s*([0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{1,2}/[0-9]{1,2}/[0-9]{4})")
    eff_date = _parse_date_token(eff_raw) if eff_raw else None
    exp_date = _parse_date_token(exp_raw) if exp_raw else None

    # VIN
    vin_match = re.search(r"\b([A-HJ-NPR-Z0-9]{17})\b", full_text)
    vin = vin_match.group(1) if vin_match else ""
    vin_valid = validate_vin_check_digit(vin) if vin else False

    # Liability limits: match compact 100/300/50 or $100,000/$300,000/$50,000, or split lines
    bi_p = bi_a = pd_a = 0
    m_triple = re.search(
        r"(?:Liability\s*Limits?|BI/PD\s*Limits?)\s*[:\-]?\s*\$?([\d,]+)\s*/\s*\$?([\d,]+)\s*/\s*\$?([\d,]+)",
        full_text,
        re.IGNORECASE,
    )
    if m_triple:
        bi_p = _normalize_limit_value(m_triple.group(1))
        bi_a = _normalize_limit_value(m_triple.group(2))
        pd_a = _normalize_limit_value(m_triple.group(3))
    else:
        m_bi = re.search(
            r"Bodily\s*Injury\s*[:\-]?\s*\$?([\d,]+)\s*/\s*\$?([\d,]+)",
            full_text,
            re.IGNORECASE,
        )
        m_pd = re.search(r"Property\s*Damage\s*[:\-]?\s*\$?([\d,]+)", full_text, re.IGNORECASE)
        if m_bi:
            bi_p = _normalize_limit_value(m_bi.group(1))
            bi_a = _normalize_limit_value(m_bi.group(2))
        if m_pd:
            pd_a = _normalize_limit_value(m_pd.group(1))

    limits_str = (
        f"{bi_p // 1000}/{bi_a // 1000}/{pd_a // 1000}"
        if (bi_p and bi_a and pd_a)
        else ""
    )

    m_comp = re.search(r"Comprehensive\s*(?:Deductible)?\s*[:\-]?\s*\$?([\d,]+)", full_text, re.IGNORECASE)
    m_coll = re.search(r"Collision\s*(?:Deductible)?\s*[:\-]?\s*\$?([\d,]+)", full_text, re.IGNORECASE)
    comp_ded = int(m_comp.group(1).replace(",", "")) if m_comp else None
    coll_ded = int(m_coll.group(1).replace(",", "")) if m_coll else None
    has_full = comp_ded is not None and coll_ded is not None

    # Empirical policy premium parsing (for strict-state §2802 drift detection)
    reported_premium: Decimal | None = None
    policy_term_months: int | None = None
    annualized_premium: Decimal | None = None
    m_six = re.search(
        r"(?:6[\s\-]*Month|Six[\s\-]*Month)\s*(?:Policy\s*)?Premium\s*[:\-]?\s*\$?([\d,]+(?:\.\d{1,2})?)",
        full_text,
        re.IGNORECASE,
    )
    m_ann = re.search(
        r"(?:12[\s\-]*Month|Annual)\s*(?:Policy\s*)?Premium\s*[:\-]?\s*\$?([\d,]+(?:\.\d{1,2})?)",
        full_text,
        re.IGNORECASE,
    )
    m_tot = re.search(
        r"(?:Total\s*(?:Policy\s*)?Premium|Policy\s*Premium)\s*[:\-]?\s*\$?([\d,]+(?:\.\d{1,2})?)",
        full_text,
        re.IGNORECASE,
    )
    if m_six:
        reported_premium = q_cent(Decimal(m_six.group(1).replace(",", "")))
        policy_term_months = 6
    elif m_ann:
        reported_premium = q_cent(Decimal(m_ann.group(1).replace(",", "")))
        policy_term_months = 12
    elif m_tot:
        reported_premium = q_cent(Decimal(m_tot.group(1).replace(",", "")))
        if eff_date is not None and exp_date is not None and 150 <= (exp_date - eff_date).days <= 215:
            policy_term_months = 6
        else:
            policy_term_months = 12
    if reported_premium is not None and policy_term_months:
        annualized_premium = q_cent(reported_premium * Decimal("12") / Decimal(policy_term_months))

    req_bi_p, req_bi_a, req_pd = _parse_required_limits(required_limits)
    limits_ok = (bi_p >= req_bi_p) and (bi_a >= req_bi_a) and (pd_a >= req_pd) and has_full
    active_ok = (
        eff_date is not None
        and eff_date <= ref_date
        and exp_date is not None
        and exp_date >= ref_date
    )
    vin_matches = True
    if expected_vin is not None and expected_vin.strip():
        exp_vin_norm = expected_vin.strip().upper()
        vin_matches = bool(vin) and (vin == exp_vin_norm)

    # Confidence scoring across 6 extracted components
    score_parts = [
        bool(carrier_name),
        bool(policy_number),
        bool(vin),
        eff_date is not None and exp_date is not None,
        bi_p > 0 and bi_a > 0 and pd_a > 0,
        has_full,
    ]
    confidence = round(sum(1 for ok in score_parts if ok) / len(score_parts), 2)

    if not vin_valid:
        issues.append("Missing or invalid ISO-3779 VIN check digit.")
    if not vin_matches:
        issues.append(
            f"PDF VIN '{vin or 'missing'}' does not match declared VIN '{expected_vin.strip().upper()}'."
        )
    if not has_full:
        issues.append("Comprehensive and/or Collision deductible missing (liability-only policy).")
    if bi_p < req_bi_p or bi_a < req_bi_a or pd_a < req_pd:
        issues.append(f"Liability limits {limits_str or 'unknown'} below program minimum {required_limits}.")
    if eff_date is None:
        issues.append("Policy effective date missing.")
    elif eff_date > ref_date:
        issues.append(f"Policy effective date {eff_date.isoformat()} is in the future (> {ref_date.isoformat()}).")
    if exp_date is None:
        issues.append("Policy expiration date missing.")
    elif exp_date < ref_date:
        issues.append(f"Policy expired on {exp_date.isoformat()} (< {ref_date.isoformat()}).")

    meets_program = limits_ok and active_ok and vin_matches
    needs_review = (confidence < 0.85) or (not meets_program) or (not vin_valid)

    return DecPageExtraction(
        document_sha256=doc_sha,
        carrier_name=carrier_name,
        policy_number=policy_number,
        named_insured=named_insured,
        vin=vin,
        vin_valid=vin_valid,
        vin_matches=vin_matches,
        policy_effective_date=eff_date,
        policy_expiration_date=exp_date,
        bi_per_person=bi_p,
        bi_per_accident=bi_a,
        pd_per_accident=pd_a,
        limits_str=limits_str,
        comp_deductible=comp_ded,
        coll_deductible=coll_ded,
        has_full_coverage=has_full,
        meets_program_limits=meets_program,
        policy_active_as_of=active_ok,
        confidence=confidence,
        needs_human_review=needs_review,
        issues=issues,
        reported_premium=reported_premium,
        policy_term_months=policy_term_months,
        annualized_premium=annualized_premium,
    )


def generate_sample_dec_page_pdf(
    output_path: Path | str | None,
    carrier: str,
    policy_number: str,
    named_insured: str,
    vin: str,
    effective_date: date,
    expiration_date: date,
    limits_str: str = "100/300/50",
    comp_deductible: int | None = 500,
    coll_deductible: int | None = 500,
    annual_premium: Decimal | None = None,
    six_month_premium: Decimal | None = None,
) -> bytes:
    """Render an Auto Insurance Declarations Page PDF via PyMuPDF for testing/fixtures."""
    lines = [
        "PERSONAL AUTO INSURANCE DECLARATIONS PAGE",
        f"Carrier: {carrier}",
        f"Policy Number: {policy_number}",
        f"Named Insured: {named_insured}",
        f"Effective Date: {effective_date.isoformat()}",
        f"Expiration Date: {expiration_date.isoformat()}",
        f"Covered Vehicle VIN: {vin}",
        f"Liability Limits: {limits_str}",
        f"Comprehensive Deductible: ${comp_deductible}" if comp_deductible is not None else "Comprehensive: Declined",
        f"Collision Deductible: ${coll_deductible}" if coll_deductible is not None else "Collision: Declined",
    ]
    if six_month_premium is not None:
        lines.append(f"6-Month Policy Premium: ${q_cent(six_month_premium)}")
    elif annual_premium is not None:
        lines.append(f"Annual Policy Premium: ${q_cent(annual_premium)}")
    doc = pymupdf.open()
    page = doc.new_page(width=612, height=792)
    y = 56
    for idx, line in enumerate(lines):
        page.insert_text((48, y), line, fontsize=13 if idx == 0 else 10)
        y += 22 if idx == 0 else 18
    pdf_bytes = doc.tobytes()
    doc.close()
    if output_path is not None:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(pdf_bytes)
    return pdf_bytes

"""RFC-5322 email-in ingestion for MileIQ/Stride CSVs and insurance dec-page PDFs."""

from __future__ import annotations

import email
import email.policy
import re
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import parseaddr


@dataclass(frozen=True)
class InboundEmailAttachment:
    """Extracted CSV or PDF attachment from a driver email."""

    filename: str
    content_type: str
    payload_bytes: bytes


@dataclass(frozen=True)
class InboundDriverEmail:
    """Parsed inbound driver email with routing capability token and attachments."""

    from_email: str
    to_email: str
    subject: str
    action_token: str
    action_hint: str
    attachments: list[InboundEmailAttachment] = field(default_factory=list)


_PLUS_ADDR_RE = re.compile(r"([a-z0-9._-]+)\+([A-Za-z0-9_-]{8,})@", re.IGNORECASE)


def parse_inbound_driver_email(raw_eml_bytes: bytes) -> InboundDriverEmail:
    """Parse an RFC-5322 email message extracting plus-addressed token and attachments."""
    msg = email.message_from_bytes(raw_eml_bytes, policy=email.policy.default)
    _, from_addr = parseaddr(str(msg.get("From", "")))
    _, to_addr = parseaddr(str(msg.get("To", "")))
    subject = str(msg.get("Subject", "")).strip()

    token = str(msg.get("X-OpenFAVR-Action-Token", "")).strip()
    action_hint = str(msg.get("X-OpenFAVR-Action-Type", "")).strip() or "email_in_mileage"

    if not token:
        for hdr in ("To", "Delivered-To", "X-Original-To"):
            raw_hdr = str(msg.get(hdr, ""))
            match = _PLUS_ADDR_RE.search(raw_hdr)
            if match:
                prefix = match.group(1).lower()
                token = match.group(2)
                if "dec" in prefix or "606" in prefix:
                    action_hint = "section_606_upload"
                else:
                    action_hint = "email_in_mileage"
                break

    attachments: list[InboundEmailAttachment] = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        disp = (part.get_content_disposition() or "").lower()
        ctype = (part.get_content_type() or "application/octet-stream").lower()
        fname = part.get_filename() or ""
        is_relevant_ext = fname.lower().endswith((".csv", ".pdf"))
        if disp in {"attachment", "inline"} or is_relevant_ext or ctype in {"text/csv", "application/pdf"}:
            payload = part.get_payload(decode=True)
            if payload:
                attachments.append(
                    InboundEmailAttachment(
                        filename=fname or ("attachment.csv" if "csv" in ctype else "attachment.pdf"),
                        content_type=ctype,
                        payload_bytes=payload,
                    )
                )

    return InboundDriverEmail(
        from_email=from_addr.lower(),
        to_email=to_addr.lower(),
        subject=subject,
        action_token=token,
        action_hint=action_hint,
        attachments=attachments,
    )


def build_sample_driver_email(
    to_addr: str,
    from_addr: str,
    subject: str,
    attachments: list[tuple[str, str, bytes]],
    body_text: str = "Submitted via driver email-in.",
    extra_headers: dict[str, str] | None = None,
) -> bytes:
    """Construct a valid RFC-5322 multipart email with CSV/PDF attachments for tests/fixtures."""
    msg = EmailMessage()
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg["Subject"] = subject
    if extra_headers:
        for k, v in extra_headers.items():
            msg[k] = v
    msg.set_content(body_text, charset="utf-8")

    for filename, mime_type, data in attachments:
        maintype, subtype = mime_type.split("/", 1) if "/" in mime_type else ("application", "octet-stream")
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
    return msg.as_bytes()

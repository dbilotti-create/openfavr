"""Production SMTP email and Slack webhook notification dispatchers."""

from __future__ import annotations

import os
import smtplib
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Any, Callable

import httpx


SmtpFactory = Callable[[str, int], Any]
HttpPostFn = Callable[[str, dict[str, Any], float], Any]


@dataclass(frozen=True)
class SmtpConfig:
    """SMTP relay configuration loaded from OPENFAVR_SMTP_* environment variables."""

    host: str
    port: int = 587
    user: str = ""
    password: str = ""
    from_email: str = "noreply@openfavr.local"
    use_tls: bool = True

    @classmethod
    def from_env(cls) -> SmtpConfig | None:
        host = os.environ.get("OPENFAVR_SMTP_HOST", "").strip()
        if not host:
            return None
        port_raw = os.environ.get("OPENFAVR_SMTP_PORT", "587").strip()
        tls_raw = os.environ.get("OPENFAVR_SMTP_USE_TLS", "true").strip().lower()
        return cls(
            host=host,
            port=int(port_raw) if port_raw else 587,
            user=os.environ.get("OPENFAVR_SMTP_USER", "").strip(),
            password=os.environ.get("OPENFAVR_SMTP_PASSWORD", ""),
            from_email=os.environ.get("OPENFAVR_SMTP_FROM", "noreply@openfavr.local").strip() or "noreply@openfavr.local",
            use_tls=tls_raw not in {"0", "false", "no"},
        )


class SmtpEmailSender:
    """Transactional email sender supporting STARTTLS and injectable SMTP transport for tests."""

    def __init__(
        self,
        config: SmtpConfig,
        smtp_factory: SmtpFactory | None = None,
    ) -> None:
        self.config = config
        self._smtp_factory = smtp_factory or (lambda host, port: smtplib.SMTP(host, port, timeout=15))

    @classmethod
    def from_env(cls, smtp_factory: SmtpFactory | None = None) -> SmtpEmailSender | None:
        cfg = SmtpConfig.from_env()
        return cls(cfg, smtp_factory=smtp_factory) if cfg is not None else None

    def send_email(self, to_email: str, subject: str, body_text: str) -> dict[str, Any]:
        """Send an email via SMTP and return a structured delivery receipt."""
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = self.config.from_email
        msg["To"] = to_email
        msg.set_content(body_text, charset="utf-8")

        client = self._smtp_factory(self.config.host, self.config.port)
        try:
            if hasattr(client, "ehlo"):
                client.ehlo()
            if self.config.use_tls and hasattr(client, "starttls"):
                client.starttls()
                if hasattr(client, "ehlo"):
                    client.ehlo()
            if self.config.user and hasattr(client, "login"):
                client.login(self.config.user, self.config.password)
            client.send_message(msg)
        finally:
            if hasattr(client, "quit"):
                try:
                    client.quit()
                except Exception:
                    pass
        return {
            "channel": "smtp",
            "to": to_email,
            "subject": subject,
            "host": self.config.host,
            "delivered": True,
        }


class SlackWebhookSender:
    """Incoming Slack webhook dispatcher with injectable POST function for tests."""

    def __init__(
        self,
        webhook_url: str,
        http_post: HttpPostFn | None = None,
        timeout: float = 10.0,
    ) -> None:
        cleaned = webhook_url.strip()
        if not cleaned:
            raise ValueError("Slack webhook_url must not be empty")
        self.webhook_url = cleaned
        self._http_post = http_post or (
            lambda url, payload, t: httpx.post(url, json=payload, timeout=t)
        )
        self.timeout = timeout

    @classmethod
    def from_env(cls, http_post: HttpPostFn | None = None) -> SlackWebhookSender | None:
        url = os.environ.get("OPENFAVR_SLACK_WEBHOOK_URL", "").strip()
        return cls(url, http_post=http_post) if url else None

    def send_webhook(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST Block Kit payload to Slack webhook and return delivery status."""
        resp = self._http_post(self.webhook_url, payload, self.timeout)
        status_code = getattr(resp, "status_code", 200)
        if hasattr(resp, "raise_for_status"):
            resp.raise_for_status()
        return {
            "channel": "slack_webhook",
            "status_code": status_code,
            "delivered": True,
        }

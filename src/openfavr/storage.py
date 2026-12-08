"""Signed expiring download tokens and pluggable local/S3-compatible encrypted blob storage."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import httpx

from .crypto import PiiVault


_PROCESS_FALLBACK_SECRET = secrets.token_urlsafe(32)


class DownloadSigner:
    """HMAC-SHA256 signer for short-lived document and export download URLs."""

    def __init__(self, secret: str) -> None:
        cleaned = secret.strip()
        if not cleaned:
            raise ValueError("Download signing secret must not be empty")
        self._secret = cleaned.encode("utf-8")

    @classmethod
    def from_env(cls, env_var: str = "OPENFAVR_DOWNLOAD_SECRET") -> DownloadSigner:
        raw = os.environ.get(env_var, "").strip()
        is_prod = os.environ.get("OPENFAVR_PRODUCTION", "").strip().lower() in {"1", "true", "yes"}
        if is_prod:
            if not raw:
                raise RuntimeError(f"{env_var} must be configured when OPENFAVR_PRODUCTION=1")
            if len(raw) < 32:
                raise RuntimeError(
                    f"{env_var} must be at least 32 characters when OPENFAVR_PRODUCTION=1 (got {len(raw)})"
                )
        return cls(raw or _PROCESS_FALLBACK_SECRET)

    def sign(self, resource_kind: str, resource_id: str, ttl_seconds: int = 300, now_unix: int | None = None) -> str:
        """Create an expiring HMAC-signed token for `<kind>|<id>`."""
        now = int(now_unix if now_unix is not None else time.time())
        exp = now + int(ttl_seconds)
        payload = f"{resource_kind}|{resource_id}|{exp}"
        sig_hex = hmac.new(self._secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        token_raw = f"{payload}|{sig_hex}"
        return base64.urlsafe_b64encode(token_raw.encode("utf-8")).decode("ascii")

    def verify(self, token: str, now_unix: int | None = None) -> tuple[str, str]:
        """Verify HMAC signature and expiry, returning `(resource_kind, resource_id)`."""
        try:
            decoded = base64.urlsafe_b64decode(token.strip().encode("ascii")).decode("utf-8")
            kind, rid, exp_s, sig_hex = decoded.split("|", 3)
            exp = int(exp_s)
        except Exception as exc:
            raise ValueError("Malformed signed download token") from exc

        payload = f"{kind}|{rid}|{exp}"
        expected = hmac.new(self._secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig_hex):
            raise ValueError("Invalid signed download token signature")

        now = int(now_unix if now_unix is not None else time.time())
        if now > exp:
            raise ValueError("Signed download token expired")
        return kind, rid


@dataclass(frozen=True)
class BlobStoreConfig:
    """Object storage configuration loaded from OPENFAVR_S3_* environment variables."""

    bucket: str
    endpoint_url: str
    access_key: str
    secret_key: str
    region: str = "auto"

    @classmethod
    def from_env(cls) -> BlobStoreConfig | None:
        bucket = os.environ.get("OPENFAVR_S3_BUCKET", "").strip()
        endpoint = os.environ.get("OPENFAVR_S3_ENDPOINT", "").strip()
        access_key = os.environ.get("OPENFAVR_S3_ACCESS_KEY", "").strip()
        secret_key = os.environ.get("OPENFAVR_S3_SECRET_KEY", "").strip()
        if not (bucket and endpoint and access_key and secret_key):
            return None
        region = os.environ.get("OPENFAVR_S3_REGION", "auto").strip() or "auto"
        return cls(
            bucket=bucket,
            endpoint_url=endpoint.rstrip("/"),
            access_key=access_key,
            secret_key=secret_key,
            region=region,
        )


class LocalEncryptedBlobStore:
    """Local filesystem blob store with optional AES-256-GCM PiiVault wrapping."""

    def __init__(self, root_dir: Path | str, pii_vault: PiiVault | None = None) -> None:
        self.root_dir = Path(root_dir)
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.pii_vault = pii_vault

    def _resolve_safe(self, key: str) -> Path:
        clean = key.strip().lstrip("/").replace("\\", "/")
        target = (self.root_dir / clean).resolve()
        if not str(target).startswith(str(self.root_dir.resolve())):
            raise ValueError(f"Unsafe blob key: {key}")
        target.parent.mkdir(parents=True, exist_ok=True)
        return target

    def put(self, key: str, data: bytes) -> str:
        payload = self.pii_vault.encrypt_blob(data, aad=f"blob:{key}") if self.pii_vault is not None else data
        target = self._resolve_safe(key)
        target.write_bytes(payload)
        return hashlib.sha256(data).hexdigest()

    def get(self, key: str) -> bytes:
        target = self._resolve_safe(key)
        raw = target.read_bytes()
        if self.pii_vault is not None and PiiVault.is_encrypted(raw):
            return self.pii_vault.decrypt_blob(raw, aad=f"blob:{key}")
        return raw


def _sign_hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _sigv4_signing_key(secret_key: str, date_stamp: str, region: str, service: str = "s3") -> bytes:
    k_date = _sign_hmac(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _sign_hmac(k_date, region)
    k_service = _sign_hmac(k_region, service)
    return _sign_hmac(k_service, "aws4_request")


class S3CompatibleBlobStore:
    """Dependency-free AWS SigV4 client for S3 / Cloudflare R2 / MinIO / RustFS."""

    def __init__(
        self,
        bucket: str,
        endpoint_url: str,
        access_key: str,
        secret_key: str,
        region: str = "auto",
        pii_vault: PiiVault | None = None,
        http_client: Callable[[str, str, dict[str, str], bytes], Any] | None = None,
    ) -> None:
        self.bucket = bucket.strip()
        self.endpoint_url = endpoint_url.rstrip("/")
        self.access_key = access_key.strip()
        self.secret_key = secret_key.strip()
        self.region = region.strip() or "auto"
        self.pii_vault = pii_vault
        self._http_client = http_client or self._default_http

    @staticmethod
    def _default_http(method: str, url: str, headers: dict[str, str], content: bytes) -> Any:
        resp = httpx.request(method, url, headers=headers, content=content, timeout=20.0)
        resp.raise_for_status()
        return resp

    def _signed_headers(self, method: str, object_key: str, payload: bytes) -> tuple[str, dict[str, str]]:
        clean_key = object_key.strip().lstrip("/")
        url = f"{self.endpoint_url}/{self.bucket}/{clean_key}"
        parsed = urlparse(url)
        now = datetime.now(timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        payload_hash = hashlib.sha256(payload).hexdigest()

        canonical_headers = (
            f"host:{parsed.netloc}\n"
            f"x-amz-content-sha256:{payload_hash}\n"
            f"x-amz-date:{amz_date}\n"
        )
        signed_headers = "host;x-amz-content-sha256;x-amz-date"
        canonical_req = "\n".join(
            [
                method.upper(),
                parsed.path or "/",
                "",
                canonical_headers,
                signed_headers,
                payload_hash,
            ]
        )
        scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                amz_date,
                scope,
                hashlib.sha256(canonical_req.encode("utf-8")).hexdigest(),
            ]
        )
        signing_key = _sigv4_signing_key(self.secret_key, date_stamp, self.region, "s3")
        signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        auth_header = (
            f"AWS4-HMAC-SHA256 Credential={self.access_key}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )
        headers = {
            "Host": parsed.netloc,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
            "Authorization": auth_header,
        }
        return url, headers

    def put(self, key: str, data: bytes) -> str:
        wire_bytes = self.pii_vault.encrypt_blob(data, aad=f"blob:{key}") if self.pii_vault is not None else data
        url, headers = self._signed_headers("PUT", key, wire_bytes)
        self._http_client("PUT", url, headers, wire_bytes)
        return hashlib.sha256(data).hexdigest()

    def get(self, key: str) -> bytes:
        url, headers = self._signed_headers("GET", key, b"")
        resp = self._http_client("GET", url, headers, b"")
        raw = getattr(resp, "content", resp)
        if not isinstance(raw, bytes):
            raw = bytes(raw)
        if self.pii_vault is not None and PiiVault.is_encrypted(raw):
            return self.pii_vault.decrypt_blob(raw, aad=f"blob:{key}")
        return raw

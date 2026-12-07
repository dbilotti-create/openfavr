"""Authenticated AES-256-GCM PII vault with key-ID envelope versioning and rotation."""

from __future__ import annotations

import base64
import os
from typing import Mapping

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class PiiDecryptionError(RuntimeError):
    """Raised when encrypted PII cannot be authenticated or decrypted."""


_PREFIX = "enc:v1:"
_PREFIX_BYTES = b"enc:v1:"
_NONCE_LEN = 12
_KEY_LEN = 32


def _decode_key(key_b64: str) -> bytes:
    cleaned = key_b64.strip()
    if not cleaned:
        raise ValueError("PII key must not be empty")
    try:
        raw = base64.urlsafe_b64decode(cleaned.encode("ascii"))
    except Exception as exc:
        raise ValueError("Invalid base64 encoding for PII key") from exc
    if len(raw) != _KEY_LEN:
        raise ValueError(f"AES-256 PII key must decode to 32 bytes, got {len(raw)}")
    return raw


class PiiVault:
    """Envelope-versioned AES-256-GCM cipher for encrypting sensitive PII at rest."""

    def __init__(
        self,
        primary_key_b64: str,
        key_id: str = "k1",
        fallback_keys: Mapping[str, str] | None = None,
    ) -> None:
        kid = key_id.strip()
        if not kid or ":" in kid:
            raise ValueError("key_id must be non-empty and must not contain ':'")
        self.key_id = kid
        self._primary_key_b64 = primary_key_b64.strip()
        self._keys: dict[str, bytes] = {kid: _decode_key(self._primary_key_b64)}
        self._fallback_keys_b64: dict[str, str] = {}
        if fallback_keys:
            for fk_id, fk_val in fallback_keys.items():
                fk_clean = fk_id.strip()
                if fk_clean and fk_clean != kid:
                    self._keys[fk_clean] = _decode_key(fk_val)
                    self._fallback_keys_b64[fk_clean] = fk_val.strip()

    @classmethod
    def generate_key(cls) -> str:
        """Generate a random 256-bit urlsafe base64-encoded AES-GCM key."""
        return base64.urlsafe_b64encode(os.urandom(_KEY_LEN)).decode("ascii")

    @classmethod
    def from_env(
        cls,
        env_var: str = "OPENFAVR_PII_KEY",
        key_id_var: str = "OPENFAVR_PII_KEY_ID",
    ) -> PiiVault | None:
        """Load a PiiVault from environment variables, or return None if unconfigured."""
        raw_key = os.environ.get(env_var, "").strip()
        if not raw_key:
            return None
        key_id = os.environ.get(key_id_var, "k1").strip() or "k1"
        return cls(raw_key, key_id=key_id)

    @staticmethod
    def is_encrypted(value: str | bytes) -> bool:
        """Return True when a value carries the OpenFAVR v1 envelope prefix."""
        if isinstance(value, bytes):
            return value.startswith(_PREFIX_BYTES)
        return value.startswith(_PREFIX)

    def with_fallback(self, key_id: str, key_b64: str) -> PiiVault:
        """Return a new PiiVault keeping this vault's primary key and adding a fallback key."""
        merged = dict(self._fallback_keys_b64)
        merged[key_id] = key_b64
        return PiiVault(self._primary_key_b64, key_id=self.key_id, fallback_keys=merged)

    def encrypt_blob(self, data: bytes, aad: str = "") -> bytes:
        """Encrypt arbitrary bytes with AES-256-GCM and return a versioned envelope."""
        nonce = os.urandom(_NONCE_LEN)
        aes = AESGCM(self._keys[self.key_id])
        ct = aes.encrypt(nonce, data, aad.encode("utf-8"))
        encoded = base64.urlsafe_b64encode(nonce + ct)
        return _PREFIX_BYTES + self.key_id.encode("ascii") + b":" + encoded

    def decrypt_blob(self, blob: bytes, aad: str = "") -> bytes:
        """Authenticate and decrypt a versioned AES-256-GCM blob."""
        if not blob.startswith(_PREFIX_BYTES):
            raise PiiDecryptionError("Blob is not encrypted with OpenFAVR v1 envelope")
        rest = blob[len(_PREFIX_BYTES) :]
        if b":" not in rest:
            raise PiiDecryptionError("Malformed encrypted PII envelope")
        kid_bytes, payload_b64 = rest.split(b":", 1)
        try:
            kid = kid_bytes.decode("ascii")
        except UnicodeDecodeError as exc:
            raise PiiDecryptionError("Invalid key_id in PII envelope") from exc
        key = self._keys.get(kid)
        if key is None:
            raise PiiDecryptionError(f"Unknown PII key_id '{kid}' for decryption")
        try:
            raw = base64.urlsafe_b64decode(payload_b64)
        except Exception as exc:
            raise PiiDecryptionError("Corrupt base64 payload in encrypted PII envelope") from exc
        if len(raw) <= _NONCE_LEN:
            raise PiiDecryptionError("Truncated ciphertext in encrypted PII envelope")
        nonce, ct = raw[:_NONCE_LEN], raw[_NONCE_LEN:]
        try:
            return AESGCM(key).decrypt(nonce, ct, aad.encode("utf-8"))
        except Exception as exc:
            raise PiiDecryptionError("AES-GCM authentication or decryption failed") from exc

    def encrypt_text(self, plaintext: str, aad: str = "") -> str:
        """Encrypt UTF-8 text and return an ASCII envelope string."""
        return self.encrypt_blob(plaintext.encode("utf-8"), aad=aad).decode("ascii")

    def decrypt_text(self, token: str, aad: str = "") -> str:
        """Decrypt an encrypted ASCII envelope string back to UTF-8 text."""
        try:
            raw = token.encode("ascii")
        except UnicodeEncodeError as exc:
            raise PiiDecryptionError("Encrypted PII token must be ASCII") from exc
        plain = self.decrypt_blob(raw, aad=aad)
        try:
            return plain.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PiiDecryptionError("Decrypted payload is not valid UTF-8") from exc

"""RFC 6962 Merkle trees and genuine ASN.1 DER RFC 3161 Trusted Timestamping (v1.0.0)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

OID_SHA256 = "2.16.840.1.101.3.4.2.1"
OID_RSA_ENCRYPTION = "1.2.840.113549.1.1.1"
OID_SHA256_WITH_RSA = "1.2.840.113549.1.1.11"
OID_SIGNED_DATA = "1.2.840.113549.1.7.2"
OID_CONTENT_TYPE = "1.2.840.113549.1.9.3"
OID_MESSAGE_DIGEST = "1.2.840.113549.1.9.4"
OID_SIGNING_TIME = "1.2.840.113549.1.9.5"
OID_CT_TST_INFO = "1.2.840.113549.1.9.16.1.4"
OID_POLICY_DEFAULT = "1.3.6.1.4.1.55555.1.1"


# ---------------------------------------------------------------------------
# RFC 6962 §2.1 Domain-Separated SHA-256 Merkle Tree
# ---------------------------------------------------------------------------


def merkle_leaf_hash(data: bytes) -> bytes:
    """RFC 6962 §2.1 leaf hash: SHA-256(0x00 || data)."""
    return hashlib.sha256(b"\x00" + data).digest()


def merkle_node_hash(left: bytes, right: bytes) -> bytes:
    """RFC 6962 §2.1 interior node hash: SHA-256(0x01 || left || right)."""
    return hashlib.sha256(b"\x01" + left + right).digest()


def build_merkle_tree(leaves: list[tuple[str, bytes]]) -> dict[str, Any]:
    """Build deterministic Merkle tree + inclusion proofs over `(key, raw_bytes)` leaves."""
    ordered = sorted(leaves, key=lambda kv: kv[0])
    if not ordered:
        empty_root = hashlib.sha256(b"").hexdigest()
        return {"root_hex": empty_root, "leaf_count": 0, "leaves": [], "proofs_by_key": {}}

    level: list[bytes] = [merkle_leaf_hash(payload) for _, payload in ordered]
    leaf_records = [
        {
            "key": k,
            "data_sha256": hashlib.sha256(payload).hexdigest(),
            "leaf_hash": level[idx].hex(),
            "index": idx,
        }
        for idx, (k, payload) in enumerate(ordered)
    ]

    proofs: list[list[dict[str, str]]] = [[] for _ in ordered]
    index_groups: list[list[int]] = [[i] for i in range(len(ordered))]

    while len(level) > 1:
        next_level: list[bytes] = []
        next_groups: list[list[int]] = []
        i = 0
        while i < len(level):
            if i + 1 < len(level):
                left_h = level[i]
                right_h = level[i + 1]
                for idx in index_groups[i]:
                    proofs[idx].append({"position": "right", "hash": right_h.hex()})
                for idx in index_groups[i + 1]:
                    proofs[idx].append({"position": "left", "hash": left_h.hex()})
                next_level.append(merkle_node_hash(left_h, right_h))
                next_groups.append(index_groups[i] + index_groups[i + 1])
                i += 2
            else:
                next_level.append(level[i])
                next_groups.append(index_groups[i])
                i += 1
        level = next_level
        index_groups = next_groups

    return {
        "root_hex": level[0].hex(),
        "leaf_count": len(ordered),
        "leaves": leaf_records,
        "proofs_by_key": {rec["key"]: proofs[rec["index"]] for rec in leaf_records},
    }


def verify_merkle_inclusion_proof(
    data: bytes,
    proof: list[dict[str, str]],
    expected_root_hex: str,
) -> bool:
    """Recompute RFC 6962 Merkle root from leaf bytes and inclusion proof."""
    cur = merkle_leaf_hash(data)
    for step in proof:
        sib = bytes.fromhex(str(step["hash"]))
        pos = step["position"]
        if pos == "right":
            cur = merkle_node_hash(cur, sib)
        elif pos == "left":
            cur = merkle_node_hash(sib, cur)
        else:
            return False
    return hmac.compare_digest(cur.hex(), expected_root_hex.lower())


# ---------------------------------------------------------------------------
# Minimal RFC-Compliant ASN.1 DER Codec
# ---------------------------------------------------------------------------


def _der_len(length: int) -> bytes:
    if length < 0x80:
        return bytes([length])
    raw = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def _der_tlv(tag: int, value: bytes) -> bytes:
    return bytes([tag]) + _der_len(len(value)) + value


def _der_seq(*items: bytes) -> bytes:
    return _der_tlv(0x30, b"".join(items))


def _der_set(*items: bytes) -> bytes:
    return _der_tlv(0x31, b"".join(sorted(items)))


def _der_explicit(tag_num: int, value: bytes) -> bytes:
    return _der_tlv(0xA0 | tag_num, value)


def _der_int(val: int) -> bytes:
    if val == 0:
        return _der_tlv(0x02, b"\x00")
    raw = val.to_bytes((val.bit_length() + 7) // 8, "big")
    if raw[0] & 0x80:
        raw = b"\x00" + raw
    return _der_tlv(0x02, raw)


def _der_bool(val: bool) -> bytes:
    return _der_tlv(0x01, b"\xff" if val else b"\x00")


def _der_null() -> bytes:
    return b"\x05\x00"


def _der_octet(data: bytes) -> bytes:
    return _der_tlv(0x04, data)


def _der_gen_time(dt: datetime) -> bytes:
    utc = dt.astimezone(timezone.utc)
    return _der_tlv(0x18, utc.strftime("%Y%m%d%H%M%SZ").encode("ascii"))


def _der_oid(oid: str) -> bytes:
    parts = [int(p) for p in oid.split(".")]
    out = bytearray([parts[0] * 40 + parts[1]])
    for p in parts[2:]:
        if p == 0:
            out.append(0)
        else:
            enc = []
            while p:
                enc.append(p & 0x7F)
                p >>= 7
            for idx, b in enumerate(reversed(enc)):
                out.append(b | (0x80 if idx < len(enc) - 1 else 0))
    return _der_tlv(0x06, bytes(out))


class _DerNode:
    __slots__ = ("tag", "header", "content", "raw")

    def __init__(self, tag: int, header: bytes, content: bytes, raw: bytes) -> None:
        self.tag = tag
        self.header = header
        self.content = content
        self.raw = raw


def _parse_der_one(buf: memoryview, pos: int = 0) -> tuple[_DerNode, int]:
    if pos >= len(buf):
        raise ValueError("Truncated DER input")
    start = pos
    tag = buf[pos]
    pos += 1
    if (tag & 0x1F) == 0x1F:
        while pos < len(buf) and (buf[pos] & 0x80):
            pos += 1
        pos += 1
    if pos >= len(buf):
        raise ValueError("Truncated DER length")
    first_len = buf[pos]
    pos += 1
    if first_len < 0x80:
        length = first_len
    elif first_len == 0x80:
        raise ValueError("Indefinite DER lengths are not supported")
    else:
        nbytes = first_len & 0x7F
        if pos + nbytes > len(buf):
            raise ValueError("Truncated DER multi-byte length")
        length = int.from_bytes(buf[pos : pos + nbytes], "big")
        pos += nbytes
    end = pos + length
    if end > len(buf):
        raise ValueError("DER element extends past buffer")
    return _DerNode(tag, bytes(buf[start:pos]), bytes(buf[pos:end]), bytes(buf[start:end])), end


def _parse_der_children(content: bytes) -> list[_DerNode]:
    view = memoryview(content)
    pos = 0
    children: list[_DerNode] = []
    while pos < len(view):
        node, pos = _parse_der_one(view, pos)
        children.append(node)
    return children


def _decode_oid(content: bytes) -> str:
    if not content:
        raise ValueError("Empty DER OID")
    first = content[0]
    parts = [first // 40, first % 40]
    val = 0
    for b in content[1:]:
        val = (val << 7) | (b & 0x7F)
        if not (b & 0x80):
            parts.append(val)
            val = 0
    return ".".join(str(p) for p in parts)


def _decode_int(content: bytes) -> int:
    return int.from_bytes(content, "big", signed=True)


def _decode_gen_time(content: bytes) -> datetime:
    txt = content.decode("ascii").strip()
    if "." in txt:
        base, frac_tz = txt.split(".", 1)
        frac = "".join(ch for ch in frac_tz if ch.isdigit())[:6].ljust(6, "0")
        dt = datetime.strptime(base, "%Y%m%d%H%M%S").replace(microsecond=int(frac), tzinfo=timezone.utc)
        return dt
    if txt.endswith("Z"):
        return datetime.strptime(txt[:-1], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    return datetime.strptime(txt, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)


def _alg_id_sha256() -> bytes:
    return _der_seq(_der_oid(OID_SHA256), _der_null())


# ---------------------------------------------------------------------------
# RFC 3161 Request / Response / Verification
# ---------------------------------------------------------------------------


def build_rfc3161_request_der(
    digest_bytes: bytes,
    *,
    nonce: int | None = None,
    cert_req: bool = True,
) -> tuple[bytes, int]:
    """Encode a DER RFC 3161 `TimeStampReq` for a 32-byte SHA-256 digest."""
    if len(digest_bytes) != 32:
        raise ValueError(f"Expected 32-byte SHA-256 digest, got {len(digest_bytes)} bytes")
    used_nonce = nonce if nonce is not None else (secrets.randbits(63) or 1)
    msg_imprint = _der_seq(_alg_id_sha256(), _der_octet(digest_bytes))
    tsq = _der_seq(
        _der_int(1),
        msg_imprint,
        _der_int(used_nonce),
        _der_bool(cert_req),
    )
    return tsq, used_nonce


class LocalTsaAuthority:
    """Self-contained RFC 3161 Time Stamping Authority (for offline tests/CI and air-gapped signing)."""

    def __init__(self, private_key: rsa.RSAPrivateKey, certificate: x509.Certificate) -> None:
        self.private_key = private_key
        self.certificate = certificate

    @classmethod
    def generate(cls, common_name: str = "OpenFAVR Internal TSA") -> "LocalTsaAuthority":
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = issuer = x509.Name(
            [
                x509.NameAttribute(NameOID.ORGANIZATION_NAME, "OpenFAVR Compliance"),
                x509.NameAttribute(NameOID.COMMON_NAME, common_name),
            ]
        )
        now = datetime.now(timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=True, key_encipherment=False, data_encipherment=False, key_agreement=False, key_cert_sign=False, crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.TIME_STAMPING]), critical=True)
            .sign(key, hashes.SHA256())
        )
        return cls(key, cert)

    @property
    def cert_pem(self) -> str:
        return self.certificate.public_bytes(serialization.Encoding.PEM).decode("ascii")

    def issue_timestamp_response(
        self,
        tsq_der: bytes,
        *,
        timestamp_utc: datetime | None = None,
        serial_number: int | None = None,
    ) -> bytes:
        """Parse DER `TimeStampReq` and return signed DER `TimeStampResp`."""
        tsq_node, _ = _parse_der_one(memoryview(tsq_der), 0)
        parts = _parse_der_children(tsq_node.content)
        if len(parts) < 2:
            raise ValueError("Invalid TimeStampReq ASN.1 sequence")
        msg_imprint_node = parts[1]
        mi_parts = _parse_der_children(msg_imprint_node.content)
        alg_parts = _parse_der_children(mi_parts[0].content)
        if _decode_oid(alg_parts[0].content) != OID_SHA256:
            raise ValueError("Unsupported hash algorithm in TimeStampReq")
        hashed_msg = mi_parts[1].content

        req_nonce: int | None = None
        for node in parts[2:]:
            if node.tag == 0x02:
                req_nonce = _decode_int(node.content)
                break

        now = (timestamp_utc or datetime.now(timezone.utc)).replace(microsecond=0)
        ser = serial_number if serial_number is not None else (secrets.randbits(62) or 1)

        tst_items = [
            _der_int(1),
            _der_oid(OID_POLICY_DEFAULT),
            _der_seq(_alg_id_sha256(), _der_octet(hashed_msg)),
            _der_int(ser),
            _der_gen_time(now),
        ]
        if req_nonce is not None:
            tst_items.append(_der_int(req_nonce))
        tst_info_der = _der_seq(*tst_items)

        tst_digest = hashlib.sha256(tst_info_der).digest()
        attr_content_type = _der_seq(_der_oid(OID_CONTENT_TYPE), _der_set(_der_oid(OID_CT_TST_INFO)))
        attr_signing_time = _der_seq(_der_oid(OID_SIGNING_TIME), _der_set(_der_tlv(0x17, now.strftime("%y%m%d%H%M%SZ").encode("ascii"))))
        attr_msg_digest = _der_seq(_der_oid(OID_MESSAGE_DIGEST), _der_set(_der_octet(tst_digest)))

        signed_attrs_set = _der_set(attr_content_type, attr_signing_time, attr_msg_digest)
        sig = self.private_key.sign(signed_attrs_set, padding.PKCS1v15(), hashes.SHA256())

        # Extract IssuerAndSerialNumber from X.509 TBSCertificate
        cert_der = self.certificate.public_bytes(serialization.Encoding.DER)
        cert_seq, _ = _parse_der_one(memoryview(cert_der), 0)
        tbs_node = _parse_der_children(cert_seq.content)[0]
        tbs_children = _parse_der_children(tbs_node.content)
        idx = 1 if tbs_children[0].tag == 0xA0 else 0
        cert_serial_raw = tbs_children[idx].raw
        cert_issuer_raw = tbs_children[idx + 2].raw
        sid = _der_seq(cert_issuer_raw, cert_serial_raw)

        signed_attrs_implicit = _der_tlv(0xA0, _parse_der_one(memoryview(signed_attrs_set), 0)[0].content)
        signer_info = _der_seq(
            _der_int(1),
            sid,
            _alg_id_sha256(),
            signed_attrs_implicit,
            _der_seq(_der_oid(OID_RSA_ENCRYPTION), _der_null()),
            _der_octet(sig),
        )
        encap = _der_seq(_der_oid(OID_CT_TST_INFO), _der_explicit(0, _der_octet(tst_info_der)))
        signed_data = _der_seq(
            _der_int(3),
            _der_set(_alg_id_sha256()),
            encap,
            _der_explicit(0, cert_der),
            _der_set(signer_info),
        )
        content_info = _der_seq(_der_oid(OID_SIGNED_DATA), _der_explicit(0, signed_data))
        pki_status = _der_seq(_der_int(0))
        return _der_seq(pki_status, content_info)


def _verify_cms_signature(cert: x509.Certificate, sig_bytes: bytes, data: bytes) -> None:
    pub = cert.public_key()
    if isinstance(pub, rsa.RSAPublicKey):
        pub.verify(sig_bytes, data, padding.PKCS1v15(), hashes.SHA256())
    elif isinstance(pub, ec.EllipticCurvePublicKey):
        pub.verify(sig_bytes, data, ec.ECDSA(hashes.SHA256()))
    else:
        raise ValueError(f"Unsupported TSA public key type: {type(pub).__name__}")


def _verify_x509_issuer_signature(issuer: x509.Certificate, child: x509.Certificate) -> None:
    pub = issuer.public_key()
    hash_alg = child.signature_hash_algorithm
    if isinstance(pub, rsa.RSAPublicKey):
        if hash_alg is None:
            raise ValueError("Unsupported RSA certificate signature hash algorithm")
        pub.verify(child.signature, child.tbs_certificate_bytes, padding.PKCS1v15(), hash_alg)
    elif isinstance(pub, ec.EllipticCurvePublicKey):
        if hash_alg is None:
            raise ValueError("Unsupported EC certificate signature hash algorithm")
        pub.verify(child.signature, child.tbs_certificate_bytes, ec.ECDSA(hash_alg))
    elif hasattr(pub, "verify"):
        pub.verify(child.signature, child.tbs_certificate_bytes)  # type: ignore[call-arg]
    else:
        raise ValueError(f"Unsupported CA public key type: {type(pub).__name__}")


def _verify_cert_against_ca_bundle(
    signer_cert: x509.Certificate,
    cms_certs: list[x509.Certificate],
    ca_certs: list[x509.Certificate],
) -> bool:
    """Verify whether signer_cert chains to a certificate in ca_certs via embedded CMS intermediates."""
    ca_fps = {c.fingerprint(hashes.SHA256()) for c in ca_certs}
    if signer_cert.fingerprint(hashes.SHA256()) in ca_fps:
        return True
    pool = list(cms_certs) + list(ca_certs)
    frontier: list[tuple[x509.Certificate, int]] = [(signer_cert, 0)]
    seen: set[bytes] = {signer_cert.fingerprint(hashes.SHA256())}
    while frontier:
        cur, depth = frontier.pop(0)
        if depth >= 8:
            continue
        for cand in pool:
            if cand.subject != cur.issuer:
                continue
            try:
                _verify_x509_issuer_signature(cand, cur)
            except Exception:
                continue
            cand_fp = cand.fingerprint(hashes.SHA256())
            if cand_fp in ca_fps:
                return True
            if cand_fp not in seen:
                seen.add(cand_fp)
                frontier.append((cand, depth + 1))
    return False


def verify_rfc3161_response(
    tsr_der: bytes,
    expected_digest_hex: str,
    *,
    expected_nonce: int | None = None,
    trusted_tsa_cert_pem: str | None = None,
    ca_bundle_pem: str | None = None,
) -> dict[str, Any]:
    """Cryptographically verify a DER RFC 3161 `TimeStampResp` and extract `TSTInfo` fields."""
    expected_bytes = bytes.fromhex(expected_digest_hex)
    if len(expected_bytes) != 32:
        raise ValueError("Expected digest must be 32-byte SHA-256 hex")

    resp_node, _ = _parse_der_one(memoryview(tsr_der), 0)
    resp_parts = _parse_der_children(resp_node.content)
    if len(resp_parts) < 2:
        raise ValueError("RFC 3161 TimeStampResp missing TimeStampToken")
    status_parts = _parse_der_children(resp_parts[0].content)
    pki_status = _decode_int(status_parts[0].content)
    if pki_status not in (0, 1):
        raise ValueError(f"RFC 3161 TSA rejected request with PKIStatus={pki_status}")

    token_ci = _parse_der_children(resp_parts[1].content)
    if _decode_oid(token_ci[0].content) != OID_SIGNED_DATA:
        raise ValueError("TimeStampToken is not CMS SignedData")
    sd_outer = _parse_der_children(token_ci[1].content)[0]
    sd_parts = _parse_der_children(sd_outer.content)

    # Extract encapContentInfo -> id-ct-TSTInfo & DER OCTET STRING
    encap_parts = _parse_der_children(sd_parts[2].content)
    if _decode_oid(encap_parts[0].content) != OID_CT_TST_INFO:
        raise ValueError("CMS SignedData eContentType is not id-ct-TSTInfo")
    econtent_octet = _parse_der_children(encap_parts[1].content)[0]
    tst_info_der = econtent_octet.content

    # Extract Certificates ([0] IMPLICIT SET OF Certificate) & SignerInfos
    certs: list[x509.Certificate] = []
    signer_infos_node: _DerNode | None = None
    for elem in sd_parts[3:]:
        if elem.tag == 0xA0:
            for c_node in _parse_der_children(elem.content):
                certs.append(x509.load_der_x509_certificate(c_node.raw))
        elif elem.tag == 0x31:
            signer_infos_node = elem

    if not certs:
        raise ValueError("CMS SignedData contains no TSA certificate")
    if signer_infos_node is None:
        raise ValueError("CMS SignedData missing SignerInfos")
    si_nodes = _parse_der_children(signer_infos_node.content)
    if not si_nodes:
        raise ValueError("CMS SignedData SignerInfos is empty")

    # Select signing certificate matching serial number if multiple certs present
    si_parts = _parse_der_children(si_nodes[0].content)
    sid_node = si_parts[1]
    signer_cert = certs[0]
    if sid_node.tag == 0x30:
        sid_children = _parse_der_children(sid_node.content)
        target_serial = _decode_int(sid_children[1].content)
        for c in certs:
            if c.serial_number == target_serial:
                signer_cert = c
                break

    # Verify ExtendedKeyUsage contains id-kp-timeStamping
    try:
        eku = signer_cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        if ExtendedKeyUsageOID.TIME_STAMPING not in list(eku):
            raise ValueError("TSA certificate lacks ExtendedKeyUsage timeStamping (1.3.6.1.5.5.7.3.8)")
    except x509.ExtensionNotFound as exc:
        raise ValueError("TSA certificate missing ExtendedKeyUsage extension") from exc

    # Verify trusted TSA cert match / issuer signature when pinned trust anchor or CA bundle is provided
    tsa_trust_status = "self_asserted_bundled_cert"
    if trusted_tsa_cert_pem:
        trusted_cert = x509.load_pem_x509_certificate(trusted_tsa_cert_pem.encode("ascii"))
        same_cert = hmac.compare_digest(
            signer_cert.fingerprint(hashes.SHA256()),
            trusted_cert.fingerprint(hashes.SHA256()),
        )
        if not same_cert:
            try:
                _verify_x509_issuer_signature(trusted_cert, signer_cert)
            except Exception as exc:
                raise ValueError(f"TSA certificate is not trusted by pinned anchor: {exc}") from exc
        tsa_trust_status = "pinned_cert_verified"
    elif ca_bundle_pem:
        ca_certs = x509.load_pem_x509_certificates(ca_bundle_pem.encode("utf-8"))
        if not ca_certs:
            raise ValueError("Provided CA bundle contains no X.509 certificates")
        if not _verify_cert_against_ca_bundle(signer_cert, certs, ca_certs):
            raise ValueError("TSA certificate chain is not trusted by provided CA bundle")
        tsa_trust_status = "ca_bundle_verified"

    # Verify CMS SignerInfo signature (handles signedAttrs [0] or direct content)
    sig_idx = 4
    signed_attrs_node: _DerNode | None = None
    if len(si_parts) >= 6 and si_parts[3].tag == 0xA0:
        signed_attrs_node = si_parts[3]
        sig_idx = 5
    signature_bytes = si_parts[sig_idx].content

    if signed_attrs_node is not None:
        attrs = _parse_der_children(signed_attrs_node.content)
        msg_digest_val: bytes | None = None
        for attr in attrs:
            a_parts = _parse_der_children(attr.content)
            a_oid = _decode_oid(a_parts[0].content)
            if a_oid == OID_MESSAGE_DIGEST:
                msg_digest_val = _parse_der_children(a_parts[1].content)[0].content
        if msg_digest_val is None:
            raise ValueError("CMS signedAttrs missing messageDigest attribute")
        actual_tst_digest = hashlib.sha256(tst_info_der).digest()
        if not hmac.compare_digest(msg_digest_val, actual_tst_digest):
            raise ValueError("CMS messageDigest does not match SHA-256 of TSTInfo")
        signed_payload = _der_tlv(0x31, signed_attrs_node.content)
        _verify_cms_signature(signer_cert, signature_bytes, signed_payload)
    else:
        _verify_cms_signature(signer_cert, signature_bytes, tst_info_der)

    # Parse and verify TSTInfo contents
    tst_node, _ = _parse_der_one(memoryview(tst_info_der), 0)
    tst_parts = _parse_der_children(tst_node.content)
    mi_parts = _parse_der_children(tst_parts[2].content)
    mi_alg_oid = _decode_oid(_parse_der_children(mi_parts[0].content)[0].content)
    if mi_alg_oid != OID_SHA256:
        raise ValueError(f"TSTInfo uses unsupported digest OID: {mi_alg_oid}")
    stamped_digest = mi_parts[1].content
    if not hmac.compare_digest(stamped_digest, expected_bytes):
        raise ValueError(
            f"RFC 3161 TSTInfo imprint {stamped_digest.hex()} != expected {expected_digest_hex}"
        )

    serial_num = _decode_int(tst_parts[3].content)
    gen_time = _decode_gen_time(tst_parts[4].content)
    tst_nonce: int | None = None
    for tail in tst_parts[5:]:
        if tail.tag == 0x02:
            tst_nonce = _decode_int(tail.content)
            break
    if expected_nonce is not None and tst_nonce != expected_nonce:
        raise ValueError(f"RFC 3161 nonce mismatch: got {tst_nonce}, expected {expected_nonce}")

    return {
        "verified": True,
        "merkle_root_sha256": stamped_digest.hex(),
        "serial_number": str(serial_num),
        "gen_time_utc": gen_time.isoformat(),
        "nonce": str(tst_nonce) if tst_nonce is not None else "",
        "tsa_subject": signer_cert.subject.rfc4514_string(),
        "tsa_cert_sha256": signer_cert.fingerprint(hashes.SHA256()).hex(),
        "tsa_cert_pem": signer_cert.public_bytes(serialization.Encoding.PEM).decode("ascii"),
        "tsa_trust_status": tsa_trust_status,
    }


def request_rfc3161_timestamp(
    merkle_root_hex: str,
    *,
    tsa_url: str | None = None,
    local_tsa: LocalTsaAuthority | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Obtain and verify an RFC 3161 timestamp token for `merkle_root_hex`."""
    digest_bytes = bytes.fromhex(merkle_root_hex)
    tsq_der, nonce = build_rfc3161_request_der(digest_bytes)

    if tsa_url:
        client_kwargs: dict[str, Any] = {"timeout": timeout}
        if transport is not None:
            client_kwargs["transport"] = transport
        with httpx.Client(**client_kwargs) as client:
            resp = client.post(
                tsa_url,
                content=tsq_der,
                headers={"Content-Type": "application/timestamp-query"},
            )
            resp.raise_for_status()
            tsr_der = resp.content
        provider = tsa_url
        trusted_pem: str | None = None
    else:
        auth = local_tsa or LocalTsaAuthority.generate()
        tsr_der = auth.issue_timestamp_response(tsq_der)
        provider = "local_rfc3161_tsa"
        trusted_pem = auth.cert_pem

    verified = verify_rfc3161_response(
        tsr_der,
        merkle_root_hex,
        expected_nonce=nonce,
        trusted_tsa_cert_pem=trusted_pem,
    )
    return {
        **verified,
        "tsa_provider": provider,
        "tsq_b64": base64.b64encode(tsq_der).decode("ascii"),
        "tsr_b64": base64.b64encode(tsr_der).decode("ascii"),
    }

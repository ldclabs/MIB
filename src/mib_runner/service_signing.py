from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

TOKEN_PREFIX = "mibtok_v1"
TOKEN_CONTEXT = "mib-service-api-token/v1"
VALID_TOKEN_SCOPES = frozenset({"submissions:write", "jobs:write", "worker:run", "compare:run", "admin"})


def canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha256_hex(value: bytes | str) -> str:
    if isinstance(value, str): value=value.encode("utf-8")
    return hashlib.sha256(value).hexdigest()


def digest_json(value: Any) -> str:
    return "sha256:" + sha256_hex(canonical_json_bytes(value))


def derive_key(root: str | bytes, purpose: str) -> bytes:
    kb=root.encode("utf-8") if isinstance(root,str) else root
    return hmac.new(kb,f"mib-service-key-v1|{purpose}".encode(),hashlib.sha256).digest()


def derive_ed25519_private_key(root: str | bytes, purpose: str) -> Ed25519PrivateKey:
    seed=derive_key(root,f"ed25519|{purpose}")
    return Ed25519PrivateKey.from_private_bytes(seed)


def public_key_b64(private_key: Ed25519PrivateKey) -> str:
    raw=private_key.public_key().public_bytes(encoding=serialization.Encoding.Raw,format=serialization.PublicFormat.Raw)
    return base64.b64encode(raw).decode("ascii")


def key_id_from_public_b64(pub_b64: str) -> str:
    return "ed25519:"+sha256_hex(base64.b64decode(pub_b64))[:24]


def sign_json_ed25519(value: Any, private_key: Ed25519PrivateKey, *, context: str) -> dict[str,str]:
    payload_digest=digest_json(value)
    msg=f"{context}|{payload_digest}".encode("utf-8")
    sig=private_key.sign(msg)
    pub=public_key_b64(private_key)
    return {"scheme":"ed25519","context":context,"payload_digest":payload_digest,"signature":base64.b64encode(sig).decode("ascii"),"public_key":pub,"key_id":key_id_from_public_b64(pub)}


def verify_json_ed25519(value: Any, signature: dict[str,Any], *, expected_context: str | None = None, expected_public_key: str | None = None) -> bool:
    try:
        if signature.get("scheme")!="ed25519": return False
        context=str(signature.get("context",""))
        if expected_context is not None and context!=expected_context:return False
        payload_digest=digest_json(value)
        if not hmac.compare_digest(str(signature.get("payload_digest","")),payload_digest):return False
        pub_b64=str(signature["public_key"])
        if expected_public_key is not None and not hmac.compare_digest(pub_b64,expected_public_key):return False
        pub=Ed25519PublicKey.from_public_bytes(base64.b64decode(pub_b64))
        pub.verify(base64.b64decode(signature["signature"]),f"{context}|{payload_digest}".encode("utf-8"))
        return True
    except Exception:
        return False


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + pad).encode("ascii"))


def issue_scoped_token(
    private_key: Ed25519PrivateKey,
    *,
    subject: str,
    scopes: list[str] | set[str] | tuple[str, ...],
    ttl_seconds: int = 3600,
    now: int | None = None,
) -> str:
    """Issue a compact Ed25519-signed scoped API credential."""
    if not isinstance(subject, str) or not subject.strip():
        raise ValueError("token subject must be a non-empty string")
    clean_scopes = sorted({str(s) for s in scopes})
    if not clean_scopes or any(s not in VALID_TOKEN_SCOPES for s in clean_scopes):
        raise ValueError(f"unsupported token scopes: {clean_scopes!r}")
    if int(ttl_seconds) <= 0:
        raise ValueError("ttl_seconds must be positive")
    issued_at = int(time.time()) if now is None else int(now)
    payload = {
        "sub": subject.strip(),
        "scopes": clean_scopes,
        "iat": issued_at,
        "exp": issued_at + int(ttl_seconds),
        "jti": secrets.token_hex(12),
    }
    encoded = _b64url_encode(canonical_json_bytes(payload))
    sig = private_key.sign(f"{TOKEN_CONTEXT}|{encoded}".encode("utf-8"))
    return f"{TOKEN_PREFIX}.{encoded}.{_b64url_encode(sig)}"


def verify_scoped_token(
    token: str,
    *,
    expected_public_key: str,
    required_scope: str | None = None,
    now: int | None = None,
) -> dict[str, Any] | None:
    """Verify an Ed25519-signed scoped API token.

    Returns the verified claims dict on success, or ``None`` if malformed,
    untrusted, or expired. Raises ``PermissionError`` when the signature is
    valid and unexpired but lacks ``required_scope``.
    """
    if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX + "."):
        return None
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != TOKEN_PREFIX:
        return None
    _, encoded, sig_part = parts
    try:
        pub = Ed25519PublicKey.from_public_bytes(base64.b64decode(expected_public_key))
        pub.verify(_b64url_decode(sig_part), f"{TOKEN_CONTEXT}|{encoded}".encode("utf-8"))
        claims = json.loads(_b64url_decode(encoded).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(claims, dict):
        return None
    current = int(time.time()) if now is None else int(now)
    exp = claims.get("exp")
    if not isinstance(exp, int) or exp <= current:
        return None
    scopes = claims.get("scopes")
    if not isinstance(scopes, list) or not all(isinstance(s, str) for s in scopes):
        return None
    if required_scope is not None and "admin" not in scopes and required_scope not in scopes:
        raise PermissionError(f"token lacks required scope {required_scope!r}")
    return claims

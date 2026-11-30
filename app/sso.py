"""Company login for the dashboard through Pomerium (27 Nov 2026).

The internal URL sits behind Pomerium (company login). Pomerium adds a signed JWT to every
request in X-Pomerium-Jwt-Assertion. We check its signature against
Pomerium's public keys, its expiry, that it was issued for this host, and that
the email belongs to an allowed company domain. No password is needed then.

    SSO_ALLOWED_DOMAINS  comma-separated; empty = company login off
    POMERIUM_JWKS_URL    https://<pomerium-host>/.well-known/pomerium/jwks.json
"""
import base64
import json
import os
import time

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from loguru import logger

JWKS_URL = os.getenv("POMERIUM_JWKS_URL", "")
ALLOWED = {d.strip().lower() for d in os.getenv("SSO_ALLOWED_DOMAINS", "").split(",")
           if d.strip()}
_keys: dict[str, ec.EllipticCurvePublicKey] = {}
_keys_at = 0.0


def _b64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _load_keys(force: bool = False) -> None:
    global _keys, _keys_at
    if _keys and not force and time.time() - _keys_at < 3600:
        return
    try:
        data = httpx.get(JWKS_URL, timeout=5).json()
        keys = {}
        for k in data.get("keys", []):
            if k.get("kty") == "EC" and k.get("crv") == "P-256":
                nums = ec.EllipticCurvePublicNumbers(int.from_bytes(_b64(k["x"]), "big"),
                                                     int.from_bytes(_b64(k["y"]), "big"), ec.SECP256R1())
                keys[k.get("kid", "")] = nums.public_key()
        if keys:
            _keys, _keys_at = keys, time.time()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"sso: could not load Pomerium keys: {exc}")


def email_from(headers, host: str) -> str | None:
    """The verified company email of the caller, or None."""
    token = headers.get("x-pomerium-jwt-assertion")
    if not token or token.count(".") != 2:
        return None
    try:
        h64, p64, s64 = token.split(".")
        header, claims, sig = json.loads(_b64(h64)), json.loads(_b64(p64)), _b64(s64)
        if header.get("alg") != "ES256" or len(sig) != 64:
            return None
        _load_keys()
        key = _keys.get(header.get("kid", "")) or (_load_keys(force=True) or _keys.get(header.get("kid", "")))
        if key is None:
            return None
        der = encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big"))
        key.verify(der, f"{h64}.{p64}".encode(), ec.ECDSA(hashes.SHA256()))
        now = time.time()
        if claims.get("exp") and now > float(claims["exp"]) + 30:
            return None
        aud = claims.get("aud")
        auds = aud if isinstance(aud, list) else [aud]
        host = (host or "").split(":")[0].lower()
        if host and not any(str(a).lower() in (host, f"https://{host}") for a in auds if a):
            return None
        email = str(claims.get("email") or "").lower()
        if "@" in email and email.rsplit("@", 1)[1] in ALLOWED:
            return email
    except (InvalidSignature, ValueError, KeyError, json.JSONDecodeError):
        return None
    return None

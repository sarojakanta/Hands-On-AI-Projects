"""Authentication primitives: password hashing, signed tokens, OIDC-ready verifier.

Token types (``typ`` claim):
* ``session``  - anonymous patient-portal session (identifies a server-side session row)
* ``staff``    - hospital staff access token
* ``mcp``      - short-lived capability token minted by the backend for one MCP tool call
"""
import base64
import hashlib
import hmac
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

import jwt

from app.core.config import get_settings
from app.core.errors import Unauthorized

ALGORITHM = "HS256"
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**14, 8, 1


# ---------------------------------------------------------------- passwords
def hash_password(password: str) -> str:
    """Hash a password with scrypt and a random salt."""
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=32)
    return "scrypt$%d$%d$%d$%s$%s" % (
        _SCRYPT_N, _SCRYPT_R, _SCRYPT_P,
        base64.b64encode(salt).decode(), base64.b64encode(digest).decode(),
    )


def verify_password(password: str, stored: str) -> bool:
    """Constant-time password verification."""
    try:
        scheme, n, r, p, salt_b64, digest_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(digest_b64)
        actual = hashlib.scrypt(password.encode(), salt=salt, n=int(n), r=int(r), p=int(p), dklen=len(expected))
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


# ------------------------------------------------------------------ tokens
def create_token(typ: str, subject: str, ttl: timedelta, extra: dict[str, Any] | None = None) -> str:
    """Create an HS256 JWT signed with ``SECRET_KEY``."""
    now = datetime.now(timezone.utc)
    claims: dict[str, Any] = {
        "typ": typ,
        "sub": subject,
        "iat": now,
        "exp": now + ttl,
        "jti": uuid.uuid4().hex,
    }
    claims.update(extra or {})
    return jwt.encode(claims, get_settings().secret, algorithm=ALGORITHM)


def decode_token(token: str, expected_typ: str) -> dict[str, Any]:
    """Validate signature, expiry and token type. Raises :class:`Unauthorized`."""
    try:
        claims = jwt.decode(token, get_settings().secret, algorithms=[ALGORITHM], options={"require": ["exp", "sub"]})
    except jwt.ExpiredSignatureError as exc:
        raise Unauthorized("Token expired", code="TOKEN_EXPIRED") from exc
    except jwt.PyJWTError as exc:
        raise Unauthorized("Invalid token", code="TOKEN_INVALID") from exc
    if claims.get("typ") != expected_typ:
        raise Unauthorized("Wrong token type", code="TOKEN_INVALID")
    return claims


def hmac_digest(*parts: str) -> str:
    """Keyed digest used for OTP codes and member-id fingerprints."""
    msg = "|".join(parts).encode()
    return hmac.new(get_settings().secret.encode(), msg, hashlib.sha256).hexdigest()


def new_reference(prefix: str) -> str:
    """Human-friendly random reference such as ``APT-7K3Q9X``."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return f"{prefix}-" + "".join(secrets.choice(alphabet) for _ in range(6))


# -------------------------------------------------------------------- OIDC
class TokenVerifier(Protocol):
    """Pluggable verifier so an external IdP can replace local staff login."""

    def verify(self, token: str) -> dict[str, Any]: ...


class OIDCTokenVerifier:
    """Verify RS256 tokens from an OIDC provider via its JWKS endpoint.

    Enabled when ``OIDC_JWKS_URL`` is configured. Claims must carry an ``email``
    matching an active staff account; the role always comes from the staff table,
    never from the token, so the IdP cannot grant privileges the hospital has not.
    This class is implemented but has not been exercised against a live IdP.
    """

    def __init__(self, jwks_url: str, issuer: str, audience: str):
        self._client = jwt.PyJWKClient(jwks_url)
        self._issuer = issuer
        self._audience = audience

    def verify(self, token: str) -> dict[str, Any]:
        try:
            key = self._client.get_signing_key_from_jwt(token)
            return jwt.decode(
                token, key.key, algorithms=["RS256"], audience=self._audience or None, issuer=self._issuer or None
            )
        except jwt.PyJWTError as exc:
            raise Unauthorized("Invalid OIDC token", code="TOKEN_INVALID") from exc


def get_oidc_verifier() -> OIDCTokenVerifier | None:
    s = get_settings()
    if s.oidc_jwks_url:
        return OIDCTokenVerifier(s.oidc_jwks_url, s.oidc_issuer, s.oidc_audience)
    return None

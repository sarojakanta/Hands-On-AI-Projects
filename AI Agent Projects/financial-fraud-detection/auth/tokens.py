"""JWT access tokens and opaque refresh tokens."""

from __future__ import annotations

import hashlib
import secrets
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import jwt
from pydantic import BaseModel, ValidationError

ACCESS_TOKEN_TYPE = "access"
_MIN_SECRET_LENGTH = {"HS256": 32, "HS384": 48, "HS512": 64}  # RFC 7518 section 3.2


class TokenError(Exception):
    """Token is missing, malformed, expired, or otherwise invalid. Message is safe to log."""


class AccessClaims(BaseModel):
    sub: str  # user id
    username: str
    roles: list[str]
    ver: int  # user.token_version at issue time
    jti: str
    iat: int
    exp: int
    iss: str
    aud: str
    typ: str


def _now() -> datetime:
    return datetime.now(UTC)


def hash_refresh_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def generate_refresh_token() -> tuple[str, str]:
    """Return (raw token for the client, SHA-256 hash for storage)."""
    raw = secrets.token_urlsafe(48)
    return raw, hash_refresh_token(raw)


class TokenService:
    def __init__(
        self,
        secret: str,
        *,
        algorithm: str = "HS256",
        issuer: str,
        audience: str,
        access_ttl: timedelta,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        minimum = _MIN_SECRET_LENGTH.get(algorithm)
        if minimum is None:
            raise ValueError(f"Unsupported JWT algorithm: {algorithm}")
        if len(secret) < minimum:
            raise ValueError(f"JWT secret must be at least {minimum} characters for {algorithm}")
        self._secret = secret
        self._algorithm = algorithm
        self._issuer = issuer
        self._audience = audience
        self.access_ttl = access_ttl
        self._clock = clock

    def create_access_token(self, *, user_id: str, username: str, roles: list[str], version: int) -> tuple[str, AccessClaims]:
        now = self._clock()
        claims = AccessClaims(
            sub=user_id,
            username=username,
            roles=sorted(roles),
            ver=version,
            jti=str(uuid.uuid4()),
            iat=int(now.timestamp()),
            exp=int((now + self.access_ttl).timestamp()),
            iss=self._issuer,
            aud=self._audience,
            typ=ACCESS_TOKEN_TYPE,
        )
        token = jwt.encode(claims.model_dump(), self._secret, algorithm=self._algorithm)
        return token, claims

    def decode_access_token(self, token: str) -> AccessClaims:
        try:
            payload = jwt.decode(
                token,
                self._secret,
                algorithms=[self._algorithm],  # explicit allow-list: rejects "none" and alg confusion
                audience=self._audience,
                issuer=self._issuer,
                options={"require": ["exp", "iat", "sub", "jti", "iss", "aud"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise TokenError("Token expired") from exc
        except jwt.InvalidTokenError as exc:
            raise TokenError(f"Invalid token: {type(exc).__name__}") from exc
        try:
            claims = AccessClaims.model_validate(payload)
        except ValidationError as exc:
            raise TokenError("Invalid token claims") from exc
        if claims.typ != ACCESS_TOKEN_TYPE:
            raise TokenError("Wrong token type")
        return claims

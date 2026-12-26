"""Authentication use cases: login, refresh rotation, logout, token validation, password change.

Failure paths commit their bookkeeping (failed-attempt counters, lockout, audit) before
raising, because the request transaction is rolled back when the API returns an error.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import NoReturn

from sqlalchemy.orm import Session

from app.config import Settings
from app.logging_config import get_logger
from auth.passwords import PasswordService, validate_password
from auth.tokens import TokenError, TokenService, generate_refresh_token, hash_refresh_token
from models.auth import RefreshToken, RevokedAccessToken, User
from repositories.auth import RefreshTokenRepository, RevokedAccessTokenRepository, UserRepository
from security.audit import AuditAction, AuditService
from security.principal import Principal
from security.rate_limit import SlidingWindowRateLimiter
from services.errors import AuthenticationError, BusinessRuleError, RateLimitedError

logger = get_logger(__name__)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def normalize_username(username: str) -> str:
    return username.strip().lower()


@dataclass(frozen=True)
class TokenPair:
    access_token: str
    refresh_token: str
    expires_in: int
    token_type: str = "bearer"


@dataclass(frozen=True)
class RequestMeta:
    ip_address: str | None = None
    user_agent: str = ""


class AuthService:
    def __init__(
        self,
        session: Session,
        settings: Settings,
        tokens: TokenService,
        passwords: PasswordService,
        login_limiter: SlidingWindowRateLimiter,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        self.session = session
        self.settings = settings
        self.tokens = tokens
        self.passwords = passwords
        self.login_limiter = login_limiter
        self.clock = clock
        self.users = UserRepository(session)
        self.refresh_tokens = RefreshTokenRepository(session)
        self.revoked = RevokedAccessTokenRepository(session)
        self.audit = AuditService(session)

    # ----------------------------------------------------------------- login
    def login(self, username: str, password: str, meta: RequestMeta) -> TokenPair:
        username = normalize_username(username)
        ip = meta.ip_address
        limit = self.login_limiter.hit(f"login:{ip}")
        if not limit.allowed:
            self.audit.record(AuditAction.LOGIN_RATE_LIMITED, outcome="DENIED", ip_address=ip,
                              details={"username": username[:64]})
            self.session.commit()
            raise RateLimitedError(limit.retry_after_seconds)

        now = self.clock()
        user = self.users.by_username(username)

        if user is not None and user.locked_until is not None and user.locked_until > now:
            self.passwords.verify(None, password)  # same work as a real check (timing)
            self.audit.record(AuditAction.LOGIN_LOCKED, actor_id=user.id, outcome="DENIED", ip_address=ip,
                              entity_type="USER", entity_id=user.id,
                              details={"locked_until": user.locked_until.isoformat()})
            self.session.commit()
            raise AuthenticationError()

        valid = self.passwords.verify(user.password_hash if user else None, password)
        if user is None or not valid or not user.is_active:
            self._record_failed_login(user, username, ip, now, inactive=bool(user and valid))
            self.session.commit()
            raise AuthenticationError()

        user.failed_login_attempts = 0
        user.locked_until = None
        user.last_login_at = now
        if self.passwords.needs_rehash(user.password_hash):
            user.password_hash = self.passwords.hash(password)
        pair = self._issue(user, meta, family_id=str(uuid.uuid4()))
        self.audit.record(AuditAction.LOGIN_SUCCESS, actor_id=user.id, ip_address=ip,
                          entity_type="USER", entity_id=user.id)
        self.session.flush()
        return pair

    def _record_failed_login(self, user: User | None, username: str, ip: str | None, now: datetime,
                             *, inactive: bool) -> None:
        if user is None:
            self.audit.record(AuditAction.LOGIN_FAILED, outcome="DENIED", ip_address=ip,
                              details={"username": username[:64], "reason": "unknown_user"})
            return
        if inactive:
            self.audit.record(AuditAction.LOGIN_FAILED, actor_id=user.id, outcome="DENIED", ip_address=ip,
                              entity_type="USER", entity_id=user.id, details={"reason": "inactive"})
            return
        user.failed_login_attempts += 1
        self.audit.record(AuditAction.LOGIN_FAILED, actor_id=user.id, outcome="DENIED", ip_address=ip,
                          entity_type="USER", entity_id=user.id,
                          details={"reason": "bad_password", "failed_attempts": user.failed_login_attempts})
        if user.failed_login_attempts >= self.settings.max_failed_logins:
            user.locked_until = now + timedelta(minutes=self.settings.lockout_minutes)
            user.failed_login_attempts = 0
            self.audit.record(AuditAction.ACCOUNT_LOCKED, actor_type="SYSTEM", outcome="SUCCESS", ip_address=ip,
                              entity_type="USER", entity_id=user.id,
                              details={"locked_until": user.locked_until.isoformat()})

    # ---------------------------------------------------------------- tokens
    def _issue(self, user: User, meta: RequestMeta, *, family_id: str) -> TokenPair:
        access, _claims = self.tokens.create_access_token(
            user_id=user.id, username=user.username, roles=user.role_names, version=user.token_version
        )
        raw, digest = generate_refresh_token()
        now = self.clock()
        self.refresh_tokens.add(
            RefreshToken(
                user_id=user.id,
                token_hash=digest,
                family_id=family_id,
                issued_at=now,
                expires_at=now + timedelta(days=self.settings.refresh_token_expire_days),
                created_ip=meta.ip_address,
                user_agent=(meta.user_agent or "")[:255],
            )
        )
        return TokenPair(access, raw, int(self.tokens.access_ttl.total_seconds()))

    def refresh(self, raw_token: str, meta: RequestMeta) -> TokenPair:
        limit = self.login_limiter.hit(f"refresh:{meta.ip_address}")
        if not limit.allowed:
            raise RateLimitedError(limit.retry_after_seconds)

        now = self.clock()
        row = self.refresh_tokens.by_hash(hash_refresh_token(raw_token))
        if row is None:
            self._refresh_failed(None, meta, "unknown_token")
        if row.revoked_at is not None:
            if row.revoked_reason == "rotated":
                # A rotated token came back: it was copied. Kill the whole login family and all access tokens.
                self.refresh_tokens.revoke_family(row.family_id, now, "reuse_detected")
                user = self.users.get(row.user_id)
                if user is not None:
                    user.token_version += 1
                self.audit.record(AuditAction.TOKEN_REUSE_DETECTED, actor_type="SYSTEM", outcome="DENIED",
                                  ip_address=meta.ip_address, entity_type="USER", entity_id=row.user_id,
                                  details={"family_id": row.family_id})
                self.session.commit()
                raise AuthenticationError("Invalid refresh token")
            self._refresh_failed(row.user_id, meta, f"revoked:{row.revoked_reason}")
        if row.expires_at <= now:
            self._refresh_failed(row.user_id, meta, "expired")
        user = self.users.get(row.user_id)
        if user is None or not user.is_active:
            self.refresh_tokens.revoke_family(row.family_id, now, "inactive_user")
            self._refresh_failed(row.user_id, meta, "inactive_user")

        pair = self._issue(user, meta, family_id=row.family_id)
        new_row = self.refresh_tokens.by_hash(hash_refresh_token(pair.refresh_token))
        row.revoked_at = now
        row.revoked_reason = "rotated"
        row.replaced_by_id = new_row.id if new_row else None
        self.audit.record(AuditAction.TOKEN_REFRESHED, actor_id=user.id, ip_address=meta.ip_address,
                          entity_type="USER", entity_id=user.id)
        self.session.flush()
        return pair

    def _refresh_failed(self, user_id: str | None, meta: RequestMeta, reason: str) -> NoReturn:
        self.audit.record(AuditAction.TOKEN_REFRESH_FAILED, actor_id=user_id, outcome="DENIED",
                          ip_address=meta.ip_address, details={"reason": reason})
        self.session.commit()
        raise AuthenticationError("Invalid refresh token")

    def authenticate(self, access_token: str) -> Principal:
        """Validate an access token and load the current user. Raises TokenError."""
        claims = self.tokens.decode_access_token(access_token)
        if self.revoked.is_revoked(claims.jti):
            raise TokenError("Token revoked")
        user = self.users.get(claims.sub)
        if user is None or not user.is_active:
            raise TokenError("User inactive or missing")
        if claims.ver != user.token_version:
            raise TokenError("Token superseded")
        # Permissions come from the database on every request, so role changes apply at once.
        return Principal(
            user_id=user.id,
            username=user.username,
            roles=frozenset(user.role_names),
            permissions=frozenset(user.permission_codes),
            token_id=claims.jti,
        )

    def logout(self, access_token: str, raw_refresh: str | None, meta: RequestMeta) -> None:
        claims = self.tokens.decode_access_token(access_token)
        if not self.revoked.is_revoked(claims.jti):
            self.revoked.add(
                RevokedAccessToken(
                    jti=claims.jti,
                    user_id=claims.sub,
                    expires_at=datetime.fromtimestamp(claims.exp, UTC),
                    revoked_at=self.clock(),
                )
            )
        if raw_refresh:
            row = self.refresh_tokens.by_hash(hash_refresh_token(raw_refresh))
            if row is not None and row.user_id == claims.sub:
                self.refresh_tokens.revoke_family(row.family_id, self.clock(), "logout")
        self.audit.record(AuditAction.LOGOUT, actor_id=claims.sub, ip_address=meta.ip_address,
                          entity_type="USER", entity_id=claims.sub)
        self.session.flush()

    # ------------------------------------------------------------- passwords
    def change_password(self, user_id: str, current: str, new: str, meta: RequestMeta) -> None:
        user = self.users.get(user_id)
        if user is None:
            raise AuthenticationError("Invalid credentials")
        if not self.passwords.verify(user.password_hash, current):
            self.audit.record(AuditAction.PASSWORD_CHANGED, actor_id=user.id, outcome="DENIED",
                              ip_address=meta.ip_address, entity_type="USER", entity_id=user.id,
                              details={"reason": "wrong_current_password"})
            self.session.commit()
            raise BusinessRuleError("Current password is incorrect")
        if current == new:
            raise BusinessRuleError("New password must differ from the current password")
        validate_password(new, min_length=self.settings.password_min_length, username=user.username)
        user.password_hash = self.passwords.hash(new)
        revoke_sessions(self.session, user, self.clock(), reason="password_change")
        self.audit.record(AuditAction.PASSWORD_CHANGED, actor_id=user.id, ip_address=meta.ip_address,
                          entity_type="USER", entity_id=user.id)
        self.session.flush()


def revoke_sessions(session: Session, user: User, when: datetime, *, reason: str) -> None:
    """Invalidate every access token (version bump) and refresh token of a user."""
    user.token_version += 1
    RefreshTokenRepository(session).revoke_all_for_user(user.id, when, reason)

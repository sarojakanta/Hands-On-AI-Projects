"""Platform user administration. Callers must already hold ``users:manage`` (checked in the API)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from app.config import Settings
from auth.passwords import PasswordService, validate_password
from auth.service import revoke_sessions
from models.auth import User
from models.enums import RoleName
from repositories.auth import RoleRepository, UserRepository
from schemas.auth import UserCreate, UserRead, UserUpdate
from schemas.common import Page
from security.audit import AuditAction, AuditService
from security.principal import Principal
from services.errors import BusinessRuleError, ConflictError, NotFoundError


def _utcnow() -> datetime:
    return datetime.now(UTC)


class UserService:
    def __init__(
        self,
        session: Session,
        settings: Settings,
        passwords: PasswordService,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        self.session = session
        self.settings = settings
        self.passwords = passwords
        self.clock = clock
        self.users = UserRepository(session)
        self.roles = RoleRepository(session)
        self.audit = AuditService(session)

    def _get(self, user_id: str) -> User:
        user = self.users.get(user_id)
        if user is None:
            raise NotFoundError("User", user_id)
        return user

    def _roles(self, names: list[RoleName]):  # type: ignore[no-untyped-def]
        roles = self.roles.by_names(names)
        if len(roles) != len(set(names)):
            raise BusinessRuleError("Unknown role; run init-db to seed roles")
        return roles

    def list_users(self, limit: int, offset: int) -> Page[UserRead]:
        items = [UserRead.model_validate(u) for u in self.users.list_ordered(limit, offset)]
        return Page(items=items, total=self.users.count(), limit=limit, offset=offset)

    def get_user(self, user_id: str) -> UserRead:
        return UserRead.model_validate(self._get(user_id))

    def create_user(self, actor: Principal | None, data: UserCreate) -> UserRead:
        if self.users.by_username(data.username) is not None:
            raise ConflictError("Username already exists")
        if self.users.by_email(str(data.email)) is not None:
            raise ConflictError("Email already exists")
        validate_password(data.password, min_length=self.settings.password_min_length, username=data.username)
        user = User(
            username=data.username,
            email=str(data.email).lower(),
            full_name=data.full_name,
            password_hash=self.passwords.hash(data.password),
            is_active=True,
            failed_login_attempts=0,
            token_version=0,
        )
        user.roles = self._roles(data.roles)
        self.users.add(user)
        self.audit.record(
            AuditAction.USER_CREATED,
            actor_type="USER" if actor else "SYSTEM",
            actor_id=actor.user_id if actor else None,
            entity_type="USER",
            entity_id=user.id,
            details={"username": user.username, "roles": user.role_names},
        )
        return UserRead.model_validate(user)

    def update_user(self, actor: Principal, user_id: str, data: UserUpdate) -> UserRead:
        user = self._get(user_id)
        changes: dict[str, object] = {}
        is_admin = RoleName.ADMIN.value in user.role_names
        loses_admin = is_admin and (
            data.is_active is False or (data.roles is not None and RoleName.ADMIN not in data.roles)
        )
        if user.id == actor.user_id and (data.is_active is False or loses_admin):
            raise BusinessRuleError("You cannot deactivate yourself or remove your own ADMIN role")
        if loses_admin and self.users.count_active_with_role(RoleName.ADMIN, exclude_user_id=user.id) == 0:
            raise BusinessRuleError("At least one active ADMIN must remain")

        if data.email is not None and data.email.lower() != user.email:
            other = self.users.by_email(str(data.email))
            if other is not None and other.id != user.id:
                raise ConflictError("Email already exists")
            changes["email"] = [user.email, str(data.email).lower()]
            user.email = str(data.email).lower()
        if data.full_name is not None and data.full_name != user.full_name:
            changes["full_name"] = [user.full_name, data.full_name]
            user.full_name = data.full_name
        security_relevant = False
        if data.roles is not None and sorted(r.value for r in set(data.roles)) != user.role_names:
            changes["roles"] = [user.role_names, sorted(r.value for r in set(data.roles))]
            user.roles = self._roles(data.roles)
            security_relevant = True
        if data.is_active is not None and data.is_active != user.is_active:
            changes["is_active"] = [user.is_active, data.is_active]
            user.is_active = data.is_active
            security_relevant = True
        if security_relevant:
            # Existing tokens carry old roles/status; force re-authentication.
            revoke_sessions(self.session, user, self.clock(), reason="account_change")
        if changes:
            self.audit.record(AuditAction.USER_UPDATED, actor_id=actor.user_id, entity_type="USER",
                              entity_id=user.id, details={"changes": changes})
        self.session.flush()
        return UserRead.model_validate(user)

    def reset_password(self, actor: Principal, user_id: str, new_password: str) -> None:
        user = self._get(user_id)
        validate_password(new_password, min_length=self.settings.password_min_length, username=user.username)
        user.password_hash = self.passwords.hash(new_password)
        user.failed_login_attempts = 0
        user.locked_until = None
        revoke_sessions(self.session, user, self.clock(), reason="password_reset")
        self.audit.record(AuditAction.PASSWORD_RESET, actor_id=actor.user_id, entity_type="USER", entity_id=user.id)

    def unlock(self, actor: Principal, user_id: str) -> UserRead:
        user = self._get(user_id)
        user.failed_login_attempts = 0
        user.locked_until = None
        self.audit.record(AuditAction.USER_UNLOCKED, actor_id=actor.user_id, entity_type="USER", entity_id=user.id)
        self.session.flush()
        return UserRead.model_validate(user)

    def revoke_user_sessions(self, actor: Principal, user_id: str) -> None:
        user = self._get(user_id)
        revoke_sessions(self.session, user, self.clock(), reason="admin_revoke")
        self.audit.record(AuditAction.SESSIONS_REVOKED, actor_id=actor.user_id, entity_type="USER", entity_id=user.id)

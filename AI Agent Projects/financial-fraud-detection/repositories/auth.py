from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime

from sqlalchemy import func, select, update

from models.auth import RefreshToken, RevokedAccessToken, Role, User
from models.enums import RoleName
from repositories.base import BaseRepository


class UserRepository(BaseRepository[User]):
    model = User

    def by_username(self, username: str) -> User | None:
        return self.session.scalar(select(User).where(User.username == username))

    def by_email(self, email: str) -> User | None:
        return self.session.scalar(select(User).where(func.lower(User.email) == email.lower()))

    def list_ordered(self, limit: int, offset: int) -> Sequence[User]:
        return self.session.scalars(select(User).order_by(User.username).limit(limit).offset(offset)).all()

    def count_active_with_role(self, role: RoleName, *, exclude_user_id: str | None = None) -> int:
        stmt = (
            select(func.count(func.distinct(User.id)))
            .select_from(User)
            .join(User.roles)
            .where(Role.name == role, User.is_active.is_(True))
        )
        if exclude_user_id:
            stmt = stmt.where(User.id != exclude_user_id)
        return int(self.session.scalar(stmt) or 0)


class RoleRepository(BaseRepository[Role]):
    model = Role

    def by_names(self, names: Iterable[RoleName]) -> list[Role]:
        wanted = set(names)
        if not wanted:
            return []
        return list(self.session.scalars(select(Role).where(Role.name.in_(wanted))).all())


class RefreshTokenRepository(BaseRepository[RefreshToken]):
    model = RefreshToken

    def by_hash(self, token_hash: str) -> RefreshToken | None:
        return self.session.scalar(select(RefreshToken).where(RefreshToken.token_hash == token_hash))

    def revoke_family(self, family_id: str, when: datetime, reason: str) -> int:
        return self.session.execute(
            update(RefreshToken)
            .where(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=when, revoked_reason=reason)
            .execution_options(synchronize_session="fetch")
        ).rowcount

    def revoke_all_for_user(self, user_id: str, when: datetime, reason: str) -> int:
        return self.session.execute(
            update(RefreshToken)
            .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=when, revoked_reason=reason)
            .execution_options(synchronize_session="fetch")
        ).rowcount


class RevokedAccessTokenRepository(BaseRepository[RevokedAccessToken]):
    model = RevokedAccessToken

    def is_revoked(self, jti: str) -> bool:
        return self.session.get(RevokedAccessToken, jti) is not None

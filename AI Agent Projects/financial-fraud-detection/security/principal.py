from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Principal:
    """An authenticated human user. Agents always act on behalf of a Principal."""

    user_id: str
    username: str
    roles: frozenset[str]
    permissions: frozenset[str]
    token_id: str | None = field(default=None, compare=False)

    def has(self, *permissions: str) -> bool:
        return all(p in self.permissions for p in permissions)

"""Idempotent seeding of reference data: roles, permission catalogue, LLM providers and default scope.

The catalogue itself lives in ``security.permissions``. Re-running this re-syncs each role's
permissions with the catalogue. Platform users are created via the CLI (``create-user``).
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from models.auth import Permission, Role
from security.permissions import PERMISSIONS, ROLE_DESCRIPTIONS, ROLE_PERMISSIONS

__all__ = ["PERMISSIONS", "ROLE_PERMISSIONS", "seed_reference_data"]


def seed_reference_data(session: Session, settings: Settings | None = None) -> dict[str, int]:
    perms = {p.code: p for p in session.scalars(select(Permission)).all()}
    for code, description in PERMISSIONS.items():
        if code not in perms:
            perms[code] = Permission(code=code, description=description)
            session.add(perms[code])
        else:
            perms[code].description = description
    session.flush()

    roles = {r.name: r for r in session.scalars(select(Role)).all()}
    for name, codes in ROLE_PERMISSIONS.items():
        role = roles.get(name)
        if role is None:
            role = Role(name=name, description=ROLE_DESCRIPTIONS[name])
            session.add(role)
            roles[name] = role
        role.permissions = [perms[c] for c in sorted(codes)]

    session.flush()
    from services.llm_service import seed_llm_defaults  # local import: avoids a module cycle

    llm = seed_llm_defaults(session, settings or get_settings())
    return {"permissions": len(perms), "roles": len(roles), **llm}

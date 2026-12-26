"""User and role administration. Every route requires ``users:manage`` (ADMIN)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Response, status
from sqlalchemy import select

from api.deps import SessionDep, UserServiceDep, require
from models.auth import Role
from schemas.auth import PasswordResetRequest, UserCreate, UserRead, UserUpdate
from schemas.common import Page
from security.permissions import P
from security.principal import Principal

router = APIRouter(tags=["users"])

AdminDep = Annotated[Principal, Depends(require(P.USERS_MANAGE))]
UserId = Annotated[str, Path(min_length=36, max_length=36, pattern=r"^[0-9a-f\-]{36}$")]


@router.get("/users", response_model=Page[UserRead])
def list_users(
    admin: AdminDep, service: UserServiceDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 100, offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[UserRead]:
    return service.list_users(limit, offset)


@router.post("/users", response_model=UserRead, status_code=status.HTTP_201_CREATED)
def create_user(body: UserCreate, admin: AdminDep, service: UserServiceDep) -> UserRead:
    return service.create_user(admin, body)


@router.get("/users/{user_id}", response_model=UserRead)
def get_user(user_id: UserId, admin: AdminDep, service: UserServiceDep) -> UserRead:
    return service.get_user(user_id)


@router.patch("/users/{user_id}", response_model=UserRead)
def update_user(user_id: UserId, body: UserUpdate, admin: AdminDep, service: UserServiceDep) -> UserRead:
    return service.update_user(admin, user_id, body)


@router.post("/users/{user_id}/reset-password", status_code=status.HTTP_204_NO_CONTENT)
def reset_password(user_id: UserId, body: PasswordResetRequest, admin: AdminDep,
                   service: UserServiceDep) -> Response:
    service.reset_password(admin, user_id, body.new_password)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/users/{user_id}/unlock", response_model=UserRead)
def unlock_user(user_id: UserId, admin: AdminDep, service: UserServiceDep) -> UserRead:
    return service.unlock(admin, user_id)


@router.post("/users/{user_id}/revoke-sessions", status_code=status.HTTP_204_NO_CONTENT)
def revoke_sessions(user_id: UserId, admin: AdminDep, service: UserServiceDep) -> Response:
    service.revoke_user_sessions(admin, user_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/roles")
def list_roles(admin: AdminDep, session: SessionDep) -> list[dict[str, object]]:
    roles = session.scalars(select(Role).order_by(Role.name)).all()
    return [
        {"name": r.name.value, "description": r.description, "permissions": sorted(p.code for p in r.permissions)}
        for r in roles
    ]

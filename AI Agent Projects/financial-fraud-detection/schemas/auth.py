from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from models.enums import RoleName
from schemas.common import ORMModel

USERNAME_PATTERN = r"^[a-z0-9][a-z0-9._-]{2,63}$"


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int


class RefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    refresh_token: str = Field(min_length=20, max_length=200)


class LogoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    refresh_token: str | None = Field(default=None, min_length=20, max_length=200)


class ChangePasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=1, max_length=128)


class MeResponse(BaseModel):
    id: str
    username: str
    roles: list[str]
    permissions: list[str]


class UserRead(ORMModel):
    id: str
    username: str
    email: str
    full_name: str
    is_active: bool
    roles: list[str]
    failed_login_attempts: int
    locked_until: datetime | None
    last_login_at: datetime | None
    created_at: datetime

    @field_validator("roles", mode="before")
    @classmethod
    def _role_names(cls, value: object) -> object:
        if isinstance(value, list) and value and not isinstance(value[0], str):
            return sorted(r.name.value for r in value)  # type: ignore[attr-defined]
        return value


class UserCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(pattern=USERNAME_PATTERN)
    email: EmailStr
    full_name: str = Field(default="", max_length=128)
    password: str = Field(min_length=1, max_length=128)
    roles: list[RoleName] = Field(min_length=1, max_length=4)

    @field_validator("username", mode="before")
    @classmethod
    def _lower(cls, value: object) -> object:
        return value.strip().lower() if isinstance(value, str) else value


class UserUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: EmailStr | None = None
    full_name: str | None = Field(default=None, max_length=128)
    is_active: bool | None = None
    roles: list[RoleName] | None = Field(default=None, min_length=1, max_length=4)


class PasswordResetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    new_password: str = Field(min_length=1, max_length=128)

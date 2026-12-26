"""Reusable portable column types."""

from __future__ import annotations

from enum import Enum

from sqlalchemy import Enum as SAEnum
from sqlalchemy import Numeric

from database.types import UTCDateTime

__all__ = ["Money", "UTCDateTime", "str_enum"]


def str_enum(enum_cls: type[Enum], length: int = 32) -> SAEnum:
    """Non-native enum stored as VARCHAR with a CHECK constraint (works on SQLite and PostgreSQL)."""
    return SAEnum(
        enum_cls,
        native_enum=False,
        create_constraint=True,
        length=length,
        values_callable=lambda e: [member.value for member in e],
        validate_strings=True,
    )


# Money: exact decimal. PostgreSQL uses NUMERIC(18,2); SQLite stores numeric affinity.
Money = Numeric(18, 2, asdecimal=True)

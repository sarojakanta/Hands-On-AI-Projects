from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.exc import IntegrityError, StatementError

import models  # noqa: F401
from database.base import Base
from database.reference_data import PERMISSIONS, seed_reference_data
from models.auth import Role
from models.banking import Account, Customer, Transaction
from models.enums import RoleName
from models.system import ModelConfiguration
from services.synthetic_data import SyntheticDataGenerator
from services.synthetic_data.loader import DatasetAlreadyLoadedError, load_dataset
from tests.conftest import alembic_config, small_config

pytestmark = pytest.mark.integration


def test_migration_creates_every_model_table(migrated_db: str) -> None:
    engine = create_engine(migrated_db)
    tables = set(inspect(engine).get_table_names())
    assert set(Base.metadata.tables) <= tables
    engine.dispose()


def test_models_and_migrations_have_no_drift(migrated_db: str) -> None:
    engine = create_engine(migrated_db)
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    engine.dispose()
    assert diff == []


def test_downgrade_and_upgrade_round_trip(tmp_path: Path) -> None:
    url = f"sqlite:///{(tmp_path / 'roundtrip.db').as_posix()}"
    cfg = alembic_config(url)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "base")
    engine = create_engine(url)
    assert set(inspect(engine).get_table_names()) <= {"alembic_version"}
    engine.dispose()
    command.upgrade(cfg, "head")


def test_reference_data_is_idempotent(db_session) -> None:  # type: ignore[no-untyped-def]
    seed_reference_data(db_session)
    seed_reference_data(db_session)
    roles = db_session.scalars(select(Role)).all()
    assert {r.name for r in roles} == set(RoleName)
    admin = next(r for r in roles if r.name == RoleName.ADMIN)
    read_only = next(r for r in roles if r.name == RoleName.READ_ONLY)
    assert {p.code for p in admin.permissions} == set(PERMISSIONS)
    assert all(not p.code.endswith((":decide", ":manage", ":run")) for p in read_only.permissions)
    assert db_session.scalar(select(func.count()).select_from(ModelConfiguration)) == 1


def test_seeded_counts_match_generated_dataset(seeded_db, db_session) -> None:  # type: ignore[no-untyped-def]
    assert db_session.scalar(select(func.count()).select_from(Customer)) == len(seeded_db.customers)
    assert db_session.scalar(select(func.count()).select_from(Transaction)) == len(seeded_db.transactions)


def test_reloading_without_replace_is_refused(seeded_db, db_session) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(DatasetAlreadyLoadedError):
        load_dataset(db_session, seeded_db)


def test_replace_reload_is_clean(seeded_db, db_session) -> None:  # type: ignore[no-untyped-def]
    other = SyntheticDataGenerator(small_config(seed=99)).generate()
    load_dataset(db_session, other, replace=True)
    assert db_session.scalar(select(func.count()).select_from(Transaction)) == len(other.transactions)
    db_session.rollback()  # leave the session-wide seeded data untouched
    assert db_session.scalar(select(func.count()).select_from(Transaction)) == len(seeded_db.transactions)


def test_datetimes_round_trip_as_utc_aware(seeded_db, db_session) -> None:  # type: ignore[no-untyped-def]
    txn = db_session.scalars(select(Transaction).limit(1)).one()
    assert txn.occurred_at.tzinfo is not None
    assert txn.occurred_at.utcoffset().total_seconds() == 0
    original = next(t for t in seeded_db.transactions if t["id"] == txn.id)
    assert txn.occurred_at == original["occurred_at"]
    assert isinstance(txn.amount, Decimal) and txn.amount == original["amount"]


def test_naive_datetime_is_rejected(seeded_db, db_session) -> None:  # type: ignore[no-untyped-def]
    txn = db_session.scalars(select(Transaction).limit(1)).one()
    txn.occurred_at = datetime(2026, 1, 1)  # naive
    with pytest.raises(StatementError):
        db_session.flush()


def test_foreign_keys_are_enforced(seeded_db, db_session) -> None:  # type: ignore[no-untyped-def]
    db_session.add(
        Account(id="ACC-BAD", customer_id="CUST-DOES-NOT-EXIST", account_number="X1", account_type="SAVINGS",
                currency="USD", balance=Decimal("1"), opened_on=datetime.now(UTC).date())
    )
    with pytest.raises(IntegrityError):
        db_session.flush()


def test_check_constraint_rejects_non_positive_amount(seeded_db, db_session) -> None:  # type: ignore[no-untyped-def]
    txn = db_session.scalars(select(Transaction).limit(1)).one()
    txn.amount = Decimal("-5")
    with pytest.raises(IntegrityError):
        db_session.flush()

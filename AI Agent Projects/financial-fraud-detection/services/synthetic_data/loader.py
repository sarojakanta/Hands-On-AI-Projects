"""Load a generated dataset into the database through SQLAlchemy Core bulk inserts."""

from __future__ import annotations

from sqlalchemy import delete, insert
from sqlalchemy.orm import Session

from app.logging_config import get_logger
from models.auth import CustomerLoginEvent
from models.banking import Account, Beneficiary, Card, Customer, Merchant, Transaction
from services.synthetic_data.generator import GeneratedDataset

logger = get_logger(__name__)

_TABLE_MODELS = {
    "customers": Customer,
    "accounts": Account,
    "cards": Card,
    "merchants": Merchant,
    "beneficiaries": Beneficiary,
    "transactions": Transaction,
    "customer_login_events": CustomerLoginEvent,
}
_BATCH = 2000


class DatasetAlreadyLoadedError(RuntimeError):
    pass


def clear_banking_data(session: Session) -> None:
    """Delete synthetic banking rows (children first). Platform users/config are untouched."""
    for model in reversed(list(_TABLE_MODELS.values())):
        session.execute(delete(model))


def load_dataset(session: Session, dataset: GeneratedDataset, *, replace: bool = False) -> dict[str, int]:
    existing = session.query(Customer).limit(1).count()
    if existing and not replace:
        raise DatasetAlreadyLoadedError("Banking data already present; use replace=True (--replace) to reload")
    if replace:
        clear_banking_data(session)

    counts: dict[str, int] = {}
    for name, rows in dataset.tables().items():
        model = _TABLE_MODELS[name]
        # Core executemany on the Table: one batched statement per chunk. (ORM bulk insert splits
        # rows into tiny groups whenever their NULL columns differ, which is ~50x slower here.)
        connection = session.connection()
        for start in range(0, len(rows), _BATCH):
            connection.execute(insert(model.__table__), rows[start : start + _BATCH])
        counts[name] = len(rows)
        logger.info("Loaded synthetic table", extra={"table": name, "rows": len(rows)})
    session.flush()
    return counts

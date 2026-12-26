"""Queries that feed the feature engine, plus risk persistence.

Batch and single-transaction scoring both get their events from here. The single path loads
exactly the events the batch replay would have seen before that transaction:
- the customer's earlier transactions (ordered by occurred_at, then id);
- other customers' earlier transactions on the same device (for the shared-device feature);
- the customer's login events in the hour up to the transaction time.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Select, and_, bindparam, func, or_, select, update
from sqlalchemy.orm import Session

from ml.features import LOGIN_WINDOW_SECONDS, BeneficiaryInfo, LoginEvent, MerchantInfo, TxnEvent
from models.auth import CustomerLoginEvent
from models.banking import Beneficiary, Customer, Merchant, Transaction
from models.fraud import FraudAlert
from models.system import MLModelRecord, RiskEngineSettings

_TXN_COLUMNS = (
    Transaction.id, Transaction.customer_id, Transaction.occurred_at, Transaction.amount,
    Transaction.transaction_type, Transaction.channel, Transaction.country, Transaction.city,
    Transaction.latitude, Transaction.longitude, Transaction.device_id, Transaction.ip_address,
    Transaction.merchant_id, Transaction.beneficiary_id,
)


def _txn_event(row: Any) -> TxnEvent:
    return TxnEvent(
        id=row.id, customer_id=row.customer_id, occurred_at=row.occurred_at, amount=float(row.amount),
        transaction_type=row.transaction_type.value, channel=row.channel.value, country=row.country,
        city=row.city, latitude=row.latitude, longitude=row.longitude, device_id=row.device_id,
        ip_address=row.ip_address, merchant_id=row.merchant_id, beneficiary_id=row.beneficiary_id,
    )


def _login_event(row: Any) -> LoginEvent:
    return LoginEvent(customer_id=row.customer_id, occurred_at=row.occurred_at, outcome=row.outcome.value,
                      device_id=row.device_id)


class RiskDataRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    # ------------------------------------------------------------- reference
    def home_countries(self, customer_ids: Iterable[str] | None = None) -> dict[str, str]:
        stmt = select(Customer.id, Customer.home_country)
        if customer_ids is not None:
            stmt = stmt.where(Customer.id.in_(set(customer_ids)))
        return {cid: country for cid, country in self.session.execute(stmt)}

    def beneficiaries(self, customer_ids: Iterable[str] | None = None) -> dict[str, BeneficiaryInfo]:
        stmt = select(Beneficiary.id, Beneficiary.added_on, Beneficiary.country, Beneficiary.internal_account_id)
        if customer_ids is not None:
            stmt = stmt.where(Beneficiary.customer_id.in_(set(customer_ids)))
        return {r.id: BeneficiaryInfo(r.id, r.added_on, r.country, r.internal_account_id)
                for r in self.session.execute(stmt)}

    def merchants(self) -> dict[str, MerchantInfo]:
        return {r.id: MerchantInfo(r.id, r.is_high_risk)
                for r in self.session.execute(select(Merchant.id, Merchant.is_high_risk))}

    # ---------------------------------------------------------------- events
    def all_transactions(self) -> list[TxnEvent]:
        stmt = select(*_TXN_COLUMNS).order_by(Transaction.occurred_at, Transaction.id)
        return [_txn_event(r) for r in self.session.execute(stmt)]

    def all_logins(self) -> list[LoginEvent]:
        stmt = select(CustomerLoginEvent.customer_id, CustomerLoginEvent.occurred_at, CustomerLoginEvent.outcome,
                      CustomerLoginEvent.device_id)
        return [_login_event(r) for r in self.session.execute(stmt)]

    def transaction_event(self, transaction_id: str) -> TxnEvent | None:
        row = self.session.execute(select(*_TXN_COLUMNS).where(Transaction.id == transaction_id)).first()
        return _txn_event(row) if row else None

    @staticmethod
    def _before(stmt: Select, when: datetime, txn_id: str) -> Select:  # type: ignore[type-arg]
        return stmt.where(or_(Transaction.occurred_at < when,
                              and_(Transaction.occurred_at == when, Transaction.id < txn_id)))

    def history_for(self, txn: TxnEvent) -> tuple[list[TxnEvent], list[LoginEvent]]:
        own = self._before(select(*_TXN_COLUMNS).where(Transaction.customer_id == txn.customer_id),
                           txn.occurred_at, txn.id)
        rows = [_txn_event(r) for r in self.session.execute(own)]
        if txn.device_id:
            shared = self._before(
                select(*_TXN_COLUMNS).where(Transaction.device_id == txn.device_id,
                                            Transaction.customer_id != txn.customer_id),
                txn.occurred_at, txn.id)
            rows += [_txn_event(r) for r in self.session.execute(shared)]
        logins_stmt = select(CustomerLoginEvent.customer_id, CustomerLoginEvent.occurred_at,
                             CustomerLoginEvent.outcome, CustomerLoginEvent.device_id).where(
            CustomerLoginEvent.customer_id == txn.customer_id,
            CustomerLoginEvent.occurred_at >= txn.occurred_at - timedelta(seconds=LOGIN_WINDOW_SECONDS),
            CustomerLoginEvent.occurred_at <= txn.occurred_at,
        )
        return rows, [_login_event(r) for r in self.session.execute(logins_stmt)]

    def customer_events(self, customer_id: str) -> tuple[list[TxnEvent], list[LoginEvent]]:
        txns = [_txn_event(r) for r in self.session.execute(
            select(*_TXN_COLUMNS).where(Transaction.customer_id == customer_id))]
        logins = [_login_event(r) for r in self.session.execute(
            select(CustomerLoginEvent.customer_id, CustomerLoginEvent.occurred_at, CustomerLoginEvent.outcome,
                   CustomerLoginEvent.device_id).where(CustomerLoginEvent.customer_id == customer_id))]
        return txns, logins

    def training_labels(self) -> dict[str, bool]:
        """Ground truth. Used only by model training and evaluation, never as a scoring input."""
        return dict(self.session.execute(select(Transaction.id, Transaction.is_fraud_label)).all())

    # ----------------------------------------------------------- persistence
    def statuses(self, ids: Sequence[str]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for start in range(0, len(ids), 900):  # stay under SQLite's bound-parameter limit
            chunk = ids[start:start + 900]
            result.update(self.session.execute(
                select(Transaction.id, Transaction.status).where(Transaction.id.in_(chunk))).all())
        return result

    def alerts_for(self, ids: Sequence[str]) -> dict[str, FraudAlert]:
        result: dict[str, FraudAlert] = {}
        for start in range(0, len(ids), 900):
            chunk = ids[start:start + 900]
            for alert in self.session.scalars(select(FraudAlert).where(FraudAlert.transaction_id.in_(chunk))):
                result[alert.transaction_id] = alert
        return result

    def update_transaction_risk(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        table = Transaction.__table__
        stmt = (update(table).where(table.c.id == bindparam("b_id"))
                .values(risk_score=bindparam("b_score"), risk_category=bindparam("b_category"),
                        risk_factors=bindparam("b_factors"), scored_at=bindparam("b_scored_at"),
                        status=bindparam("b_status")))
        connection = self.session.connection()
        for start in range(0, len(rows), 2000):
            connection.execute(stmt, rows[start:start + 2000])

    # ---------------------------------------------------------- config/model
    def latest_settings(self) -> RiskEngineSettings | None:
        return self.session.scalar(select(RiskEngineSettings).order_by(RiskEngineSettings.version.desc()).limit(1))

    def next_settings_version(self) -> int:
        return int(self.session.scalar(select(func.coalesce(func.max(RiskEngineSettings.version), 0))) or 0) + 1

    def active_model_record(self) -> MLModelRecord | None:
        return self.session.scalar(select(MLModelRecord).where(MLModelRecord.is_active.is_(True)))

    def deactivate_models(self) -> None:
        self.session.execute(update(MLModelRecord).values(is_active=False))

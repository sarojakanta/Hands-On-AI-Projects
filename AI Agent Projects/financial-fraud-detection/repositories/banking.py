from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import Select, func, or_, select

from models.auth import CustomerLoginEvent
from models.banking import Account, Beneficiary, Card, Customer, Merchant, Transaction
from repositories.base import BaseRepository
from schemas.banking import TransactionFilter


class CustomerRepository(BaseRepository[Customer]):
    model = Customer


class AccountRepository(BaseRepository[Account]):
    model = Account

    def for_customer(self, customer_id: str) -> Sequence[Account]:
        return self.session.scalars(select(Account).where(Account.customer_id == customer_id)).all()


class CardRepository(BaseRepository[Card]):
    model = Card


class MerchantRepository(BaseRepository[Merchant]):
    model = Merchant


class BeneficiaryRepository(BaseRepository[Beneficiary]):
    model = Beneficiary


class LoginEventRepository(BaseRepository[CustomerLoginEvent]):
    model = CustomerLoginEvent


class TransactionRepository(BaseRepository[Transaction]):
    model = Transaction

    @staticmethod
    def _apply_filter(stmt: Select, f: TransactionFilter) -> Select:  # type: ignore[type-arg]
        if f.customer_id:
            stmt = stmt.where(Transaction.customer_id == f.customer_id)
        if f.account_id:
            stmt = stmt.where(Transaction.account_id == f.account_id)
        if f.transaction_type:
            stmt = stmt.where(Transaction.transaction_type == f.transaction_type)
        if f.status:
            stmt = stmt.where(Transaction.status == f.status)
        if f.risk_category:
            stmt = stmt.where(Transaction.risk_category == f.risk_category)
        if f.min_amount is not None:
            stmt = stmt.where(Transaction.amount >= f.min_amount)
        if f.max_amount is not None:
            stmt = stmt.where(Transaction.amount <= f.max_amount)
        if f.transaction_id:
            stmt = stmt.where(Transaction.id.ilike(f"%{f.transaction_id}%"))
        if f.search:
            # Bound parameter: user input never becomes SQL text.
            like = f"%{f.search}%"
            stmt = stmt.where(
                or_(
                    Transaction.id.ilike(like),
                    Transaction.customer_id.ilike(like),
                    Transaction.account_id.ilike(like),
                    Transaction.city.ilike(like),
                )
            )
        return stmt

    def search(self, f: TransactionFilter, limit: int, offset: int) -> tuple[Sequence[Transaction], int]:
        base = self._apply_filter(select(Transaction), f)
        total = int(self.session.scalar(select(func.count()).select_from(base.subquery())) or 0)
        rows = self.session.scalars(
            base.order_by(Transaction.occurred_at.desc()).limit(limit).offset(offset)
        ).all()
        return rows, total

    def count_labelled_fraud(self) -> int:
        stmt = select(func.count()).select_from(Transaction).where(Transaction.is_fraud_label.is_(True))
        return int(self.session.scalar(stmt) or 0)

    def daily_volume(self) -> list[tuple[str, int, float]]:
        day = func.date(Transaction.occurred_at)
        stmt = (
            select(day, func.count(), func.coalesce(func.sum(Transaction.amount), 0))
            .group_by(day)
            .order_by(day)
        )
        return [(str(d), int(n), float(total)) for d, n, total in self.session.execute(stmt).all()]

    def type_breakdown(self) -> list[tuple[str, int, float]]:
        stmt = select(
            Transaction.transaction_type, func.count(), func.coalesce(func.sum(Transaction.amount), 0)
        ).group_by(Transaction.transaction_type)
        return [(t.value, int(n), float(total)) for t, n, total in self.session.execute(stmt).all()]

    def pattern_counts(self) -> dict[str, int]:
        stmt = select(Transaction.fraud_pattern, func.count()).group_by(Transaction.fraud_pattern)
        return {pattern.value: int(n) for pattern, n in self.session.execute(stmt).all()}

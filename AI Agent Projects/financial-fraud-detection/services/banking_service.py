"""Read-side banking service used by the API. Business logic lives here, not in routes."""

from __future__ import annotations

from sqlalchemy.orm import Session

from repositories.banking import (
    AccountRepository,
    BeneficiaryRepository,
    CardRepository,
    CustomerRepository,
    LoginEventRepository,
    MerchantRepository,
    TransactionRepository,
)
from schemas.banking import (
    AccountRead,
    CustomerRead,
    DailyVolume,
    DatasetSummary,
    TransactionFilter,
    TransactionRead,
    TransactionStats,
    TypeBreakdown,
)
from schemas.common import Page
from services.errors import NotFoundError

__all__ = ["BankingService", "NotFoundError"]


class BankingService:
    def __init__(self, session: Session) -> None:
        self.customers = CustomerRepository(session)
        self.accounts = AccountRepository(session)
        self.cards = CardRepository(session)
        self.merchants = MerchantRepository(session)
        self.beneficiaries = BeneficiaryRepository(session)
        self.transactions = TransactionRepository(session)
        self.logins = LoginEventRepository(session)

    def summary(self) -> DatasetSummary:
        return DatasetSummary(
            customers=self.customers.count(),
            accounts=self.accounts.count(),
            cards=self.cards.count(),
            merchants=self.merchants.count(),
            beneficiaries=self.beneficiaries.count(),
            transactions=self.transactions.count(),
            labelled_fraud_transactions=self.transactions.count_labelled_fraud(),
            login_events=self.logins.count(),
            fraud_patterns=self.transactions.pattern_counts(),
        )

    def transaction_stats(self) -> TransactionStats:
        return TransactionStats(
            daily=[DailyVolume(day=d, count=n, total_amount=t) for d, n, t in self.transactions.daily_volume()],
            by_type=[
                TypeBreakdown(transaction_type=k, count=n, total_amount=t)
                for k, n, t in self.transactions.type_breakdown()
            ],
        )

    def list_customers(self, limit: int, offset: int) -> Page[CustomerRead]:
        items = [CustomerRead.model_validate(c) for c in self.customers.list(limit, offset)]
        return Page(items=items, total=self.customers.count(), limit=limit, offset=offset)

    def get_customer(self, customer_id: str) -> CustomerRead:
        customer = self.customers.get(customer_id)
        if customer is None:
            raise NotFoundError("Customer", customer_id)
        return CustomerRead.model_validate(customer)

    def customer_accounts(self, customer_id: str) -> list[AccountRead]:
        self.get_customer(customer_id)
        return [AccountRead.model_validate(a) for a in self.accounts.for_customer(customer_id)]

    def search_transactions(self, f: TransactionFilter, limit: int, offset: int) -> Page[TransactionRead]:
        rows, total = self.transactions.search(f, limit, offset)
        return Page(
            items=[TransactionRead.model_validate(t) for t in rows], total=total, limit=limit, offset=offset
        )

    def get_transaction(self, transaction_id: str) -> TransactionRead:
        txn = self.transactions.get(transaction_id)
        if txn is None:
            raise NotFoundError("Transaction", transaction_id)
        return TransactionRead.model_validate(txn)

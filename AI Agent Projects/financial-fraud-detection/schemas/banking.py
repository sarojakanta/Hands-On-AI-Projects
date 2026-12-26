from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from pydantic import Field

from models.enums import (
    AccountStatus,
    AccountType,
    CustomerSegment,
    KycStatus,
    RiskCategory,
    TransactionChannel,
    TransactionStatus,
    TransactionType,
)
from schemas.common import ORMModel


class CustomerRead(ORMModel):
    id: str
    full_name: str
    email: str
    home_country: str
    home_city: str
    segment: CustomerSegment
    kyc_status: KycStatus
    customer_since: date


class AccountRead(ORMModel):
    id: str
    customer_id: str
    account_number: str
    account_type: AccountType
    currency: str
    balance: Decimal
    status: AccountStatus
    opened_on: date


class TransactionRead(ORMModel):
    id: str
    customer_id: str
    account_id: str
    card_id: str | None
    merchant_id: str | None
    beneficiary_id: str | None
    transaction_type: TransactionType
    channel: TransactionChannel
    amount: Decimal
    currency: str
    occurred_at: datetime
    country: str
    city: str
    status: TransactionStatus
    risk_score: float | None
    risk_category: RiskCategory | None


class TransactionFilter(ORMModel):
    customer_id: str | None = Field(default=None, max_length=36)
    account_id: str | None = Field(default=None, max_length=36)
    transaction_type: TransactionType | None = None
    status: TransactionStatus | None = None
    risk_category: RiskCategory | None = None
    min_amount: Decimal | None = Field(default=None, ge=0)
    max_amount: Decimal | None = Field(default=None, ge=0)
    search: str | None = Field(default=None, max_length=64)
    # Part of a transaction ID, case-insensitive (e.g. "64844F" finds TXN-64844F179F554C46).
    transaction_id: str | None = Field(default=None, max_length=36)


class DailyVolume(ORMModel):
    day: str
    count: int
    total_amount: float


class TypeBreakdown(ORMModel):
    transaction_type: str
    count: int
    total_amount: float


class TransactionStats(ORMModel):
    daily: list[DailyVolume]
    by_type: list[TypeBreakdown]


class DatasetSummary(ORMModel):
    customers: int
    accounts: int
    cards: int
    merchants: int
    beneficiaries: int
    transactions: int
    labelled_fraud_transactions: int
    login_events: int
    fraud_patterns: dict[str, int]

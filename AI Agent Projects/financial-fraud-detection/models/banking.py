"""Core banking entities: customers, accounts, cards, merchants, beneficiaries, transactions."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Date,
    Float,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from database.base import Base, TimestampMixin
from models.enums import (
    AccountStatus,
    AccountType,
    CardStatus,
    CardType,
    CustomerSegment,
    FraudPattern,
    KycStatus,
    RiskCategory,
    TransactionChannel,
    TransactionStatus,
    TransactionType,
)
from models.types import Money, UTCDateTime, str_enum


class Customer(TimestampMixin, Base):
    __tablename__ = "customers"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)  # e.g. CUST-000001
    full_name: Mapped[str] = mapped_column(String(128))
    email: Mapped[str] = mapped_column(String(255), unique=True)
    phone: Mapped[str] = mapped_column(String(32))
    date_of_birth: Mapped[date] = mapped_column(Date)
    home_country: Mapped[str] = mapped_column(String(2))
    home_city: Mapped[str] = mapped_column(String(64))
    segment: Mapped[CustomerSegment] = mapped_column(str_enum(CustomerSegment))
    kyc_status: Mapped[KycStatus] = mapped_column(str_enum(KycStatus))
    customer_since: Mapped[date] = mapped_column(Date)
    # Synthetic-only: hidden role used to generate mule networks. Not exposed to scoring.
    is_synthetic_mule: Mapped[bool] = mapped_column(Boolean, default=False)

    accounts: Mapped[list[Account]] = relationship(back_populates="customer")
    cards: Mapped[list[Card]] = relationship(back_populates="customer")
    beneficiaries: Mapped[list[Beneficiary]] = relationship(back_populates="customer")


class Account(TimestampMixin, Base):
    __tablename__ = "accounts"
    __table_args__ = (CheckConstraint("balance >= -1000000", name="balance_floor"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)  # e.g. ACC-0000001
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id", ondelete="CASCADE"), index=True)
    account_number: Mapped[str] = mapped_column(String(34), unique=True)  # synthetic, IBAN-length
    account_type: Mapped[AccountType] = mapped_column(str_enum(AccountType))
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    balance: Mapped[Decimal] = mapped_column(Money, default=Decimal("0"))
    status: Mapped[AccountStatus] = mapped_column(str_enum(AccountStatus), default=AccountStatus.ACTIVE)
    opened_on: Mapped[date] = mapped_column(Date)

    customer: Mapped[Customer] = relationship(back_populates="accounts")
    cards: Mapped[list[Card]] = relationship(back_populates="account")


class Card(TimestampMixin, Base):
    __tablename__ = "cards"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id", ondelete="CASCADE"), index=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    # Only masked PAN is stored (PCI-style). No full card numbers, no CVV.
    masked_pan: Mapped[str] = mapped_column(String(19))
    card_type: Mapped[CardType] = mapped_column(str_enum(CardType))
    network: Mapped[str] = mapped_column(String(16))
    status: Mapped[CardStatus] = mapped_column(str_enum(CardStatus), default=CardStatus.ACTIVE)
    daily_limit: Mapped[Decimal] = mapped_column(Money)
    expires_on: Mapped[date] = mapped_column(Date)

    customer: Mapped[Customer] = relationship(back_populates="cards")
    account: Mapped[Account] = relationship(back_populates="cards")


class Merchant(TimestampMixin, Base):
    __tablename__ = "merchants"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    mcc: Mapped[str] = mapped_column(String(4), index=True)  # merchant category code
    category: Mapped[str] = mapped_column(String(64))
    country: Mapped[str] = mapped_column(String(2))
    city: Mapped[str] = mapped_column(String(64))
    is_high_risk: Mapped[bool] = mapped_column(Boolean, default=False)


class Beneficiary(TimestampMixin, Base):
    __tablename__ = "beneficiaries"
    __table_args__ = (UniqueConstraint("customer_id", "account_number", name="uq_beneficiary_customer_account"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    account_number: Mapped[str] = mapped_column(String(34), index=True)
    bank_name: Mapped[str] = mapped_column(String(128))
    country: Mapped[str] = mapped_column(String(2))
    # If the beneficiary account is held at our bank, link it (enables mule network detection).
    internal_account_id: Mapped[str | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    added_on: Mapped[datetime] = mapped_column(UTCDateTime())
    is_blocked: Mapped[bool] = mapped_column(Boolean, default=False)

    customer: Mapped[Customer] = relationship(back_populates="beneficiaries")


class Transaction(TimestampMixin, Base):
    __tablename__ = "transactions"
    __table_args__ = (
        CheckConstraint("amount > 0", name="amount_positive"),
        Index("ix_transactions_account_time", "account_id", "occurred_at"),
        Index("ix_transactions_customer_time", "customer_id", "occurred_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)  # e.g. TXN-00000001
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id", ondelete="CASCADE"), index=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    card_id: Mapped[str | None] = mapped_column(ForeignKey("cards.id", ondelete="SET NULL"), nullable=True)
    merchant_id: Mapped[str | None] = mapped_column(
        ForeignKey("merchants.id", ondelete="SET NULL"), nullable=True, index=True
    )
    beneficiary_id: Mapped[str | None] = mapped_column(
        ForeignKey("beneficiaries.id", ondelete="SET NULL"), nullable=True, index=True
    )
    transaction_type: Mapped[TransactionType] = mapped_column(str_enum(TransactionType), index=True)
    channel: Mapped[TransactionChannel] = mapped_column(str_enum(TransactionChannel))
    amount: Mapped[Decimal] = mapped_column(Money)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    occurred_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    country: Mapped[str] = mapped_column(String(2))
    city: Mapped[str] = mapped_column(String(64))
    latitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    longitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    device_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True, index=True)
    description: Mapped[str] = mapped_column(String(255), default="")
    status: Mapped[TransactionStatus] = mapped_column(
        str_enum(TransactionStatus), default=TransactionStatus.COMPLETED, index=True
    )
    # Populated by the scoring engine (Phase 3).
    risk_score: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    risk_category: Mapped[RiskCategory | None] = mapped_column(str_enum(RiskCategory), nullable=True, index=True)
    risk_factors: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)
    scored_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)

    # Ground-truth labels (synthetic history only). Used to train/evaluate ML, never as a scoring input.
    is_fraud_label: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    fraud_pattern: Mapped[FraudPattern] = mapped_column(str_enum(FraudPattern), default=FraudPattern.NONE)

    customer: Mapped[Customer] = relationship()
    account: Mapped[Account] = relationship()
    card: Mapped[Card | None] = relationship()
    merchant: Mapped[Merchant | None] = relationship()
    beneficiary: Mapped[Beneficiary | None] = relationship()

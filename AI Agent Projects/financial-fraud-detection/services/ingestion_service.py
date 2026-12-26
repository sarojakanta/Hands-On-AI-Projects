"""Simulated transaction ingestion: validate, store, score, alert.

This is a POC. It does not move money, change balances or contact any banking system.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from models.banking import Account, Beneficiary, Card, Customer, Merchant, Transaction
from models.enums import (
    AccountStatus,
    CardStatus,
    FraudPattern,
    TransactionChannel,
    TransactionStatus,
    TransactionType,
)
from schemas.risk import TransactionCreate
from security.audit import AuditAction, AuditService
from security.principal import Principal
from services.confirmation_service import ConfirmationService
from services.errors import BusinessRuleError
from services.risk_service import RiskService

MAX_CLOCK_SKEW = timedelta(minutes=5)
MAX_BACKDATE = timedelta(days=30)

_REQUIRES = {
    TransactionType.TRANSFER: {"beneficiary_id"},
    TransactionType.CARD_PURCHASE: {"card_id", "merchant_id"},
    TransactionType.ONLINE_PURCHASE: {"merchant_id"},
}
_FORBIDS = {
    TransactionType.DEPOSIT: {"beneficiary_id", "merchant_id", "card_id"},
    TransactionType.WITHDRAWAL: {"beneficiary_id", "merchant_id"},
    TransactionType.BILL_PAYMENT: {"card_id"},
}
_ALLOWED_CHANNELS = {
    TransactionType.WITHDRAWAL: {TransactionChannel.ATM, TransactionChannel.BRANCH},
    TransactionType.CARD_PURCHASE: {TransactionChannel.POS, TransactionChannel.ONLINE},
    TransactionType.ONLINE_PURCHASE: {TransactionChannel.ONLINE, TransactionChannel.MOBILE},
    TransactionType.TRANSFER: {TransactionChannel.ONLINE, TransactionChannel.MOBILE, TransactionChannel.BRANCH},
}


def _utcnow() -> datetime:
    return datetime.now(UTC)


class IngestionService:
    def __init__(self, session: Session, risk: RiskService, clock: Callable[[], datetime] = _utcnow,
                 confirmations: ConfirmationService | None = None) -> None:
        self.session = session
        self.risk = risk
        self.clock = clock
        self.confirmations = confirmations
        self.audit = AuditService(session)

    def _validate(self, data: TransactionCreate) -> None:
        problems: list[str] = []
        now = self.clock()
        if data.occurred_at > now + MAX_CLOCK_SKEW:
            problems.append("occurred_at is in the future")
        if data.occurred_at < now - MAX_BACKDATE:
            problems.append("occurred_at is more than 30 days in the past")
        present = {k for k in ("beneficiary_id", "merchant_id", "card_id") if getattr(data, k)}
        missing = _REQUIRES.get(data.transaction_type, set()) - present
        if missing:
            problems.append(f"{data.transaction_type.value} requires {', '.join(sorted(missing))}")
        forbidden = _FORBIDS.get(data.transaction_type, set()) & present
        if forbidden:
            problems.append(f"{data.transaction_type.value} must not have {', '.join(sorted(forbidden))}")
        allowed = _ALLOWED_CHANNELS.get(data.transaction_type)
        if allowed and data.channel not in allowed:
            problems.append(f"channel {data.channel.value} is not valid for {data.transaction_type.value}")
        if (data.latitude is None) != (data.longitude is None):
            problems.append("latitude and longitude must be given together")

        customer = self.session.get(Customer, data.customer_id)
        account = self.session.get(Account, data.account_id)
        if customer is None:
            problems.append("customer not found")
        if account is None or account.customer_id != data.customer_id:
            problems.append("account not found for this customer")
        elif account.status != AccountStatus.ACTIVE:
            problems.append(f"account is {account.status.value}")
        elif account.currency != data.currency:
            problems.append("currency does not match the account currency")
        if data.card_id:
            card = self.session.get(Card, data.card_id)
            if card is None or card.customer_id != data.customer_id:
                problems.append("card not found for this customer")
            elif card.status != CardStatus.ACTIVE:
                problems.append(f"card is {card.status.value}")
        if data.beneficiary_id:
            ben = self.session.get(Beneficiary, data.beneficiary_id)
            if ben is None or ben.customer_id != data.customer_id:
                problems.append("beneficiary not found for this customer")
            elif ben.is_blocked:
                problems.append("beneficiary is blocked")
        if data.merchant_id and self.session.get(Merchant, data.merchant_id) is None:
            problems.append("merchant not found")
        if problems:
            # Generic entity messages: they never reveal whether another customer's entity exists.
            raise BusinessRuleError("Invalid transaction: " + "; ".join(problems))

    def ingest(self, actor: Principal, data: TransactionCreate):  # type: ignore[no-untyped-def]
        self._validate(data)
        txn = Transaction(
            id=f"TXN-{uuid.uuid4().hex[:16].upper()}",
            customer_id=data.customer_id, account_id=data.account_id, card_id=data.card_id,
            merchant_id=data.merchant_id, beneficiary_id=data.beneficiary_id,
            transaction_type=data.transaction_type, channel=data.channel, amount=data.amount,
            currency=data.currency, occurred_at=data.occurred_at.astimezone(UTC), country=data.country,
            city=data.city, latitude=data.latitude, longitude=data.longitude, device_id=data.device_id,
            ip_address=str(data.ip_address) if data.ip_address else None, description=data.description,
            status=TransactionStatus.COMPLETED,
            # Ingested transactions carry no ground truth.
            is_fraud_label=False, fraud_pattern=FraudPattern.NONE,
        )
        self.session.add(txn)
        self.session.flush()
        assessment = self.risk.score_transaction(txn.id)
        self.session.refresh(txn)
        alert = self.risk.data.alerts_for([txn.id]).get(txn.id)
        challenge = self.confirmations.hold(txn, alert) if self.confirmations else None
        self.audit.record(AuditAction.TRANSACTION_INGESTED, actor_id=actor.user_id, entity_type="TRANSACTION",
                          entity_id=txn.id, details={"score": assessment.score, "category": assessment.category,
                                                     "alert": alert.id if alert else None,
                                                     "held": challenge is not None})
        return txn, assessment, alert

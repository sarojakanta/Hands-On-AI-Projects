"""Domain enumerations. Stored as strings (non-native enums) for DB portability."""

from __future__ import annotations

from enum import StrEnum


class RoleName(StrEnum):
    ADMIN = "ADMIN"
    FRAUD_ANALYST = "FRAUD_ANALYST"
    INVESTIGATOR = "INVESTIGATOR"
    READ_ONLY = "READ_ONLY"


class CustomerSegment(StrEnum):
    RETAIL = "RETAIL"
    PREMIUM = "PREMIUM"
    BUSINESS = "BUSINESS"
    STUDENT = "STUDENT"


class KycStatus(StrEnum):
    VERIFIED = "VERIFIED"
    PENDING = "PENDING"
    EXPIRED = "EXPIRED"


class AccountType(StrEnum):
    SAVINGS = "SAVINGS"
    CURRENT = "CURRENT"
    BUSINESS = "BUSINESS"


class AccountStatus(StrEnum):
    ACTIVE = "ACTIVE"
    DORMANT = "DORMANT"
    FROZEN = "FROZEN"
    CLOSED = "CLOSED"


class CardType(StrEnum):
    DEBIT = "DEBIT"
    CREDIT = "CREDIT"


class CardStatus(StrEnum):
    ACTIVE = "ACTIVE"
    BLOCKED = "BLOCKED"
    EXPIRED = "EXPIRED"


class TransactionType(StrEnum):
    TRANSFER = "TRANSFER"
    WITHDRAWAL = "WITHDRAWAL"
    DEPOSIT = "DEPOSIT"
    CARD_PURCHASE = "CARD_PURCHASE"
    ONLINE_PURCHASE = "ONLINE_PURCHASE"
    BILL_PAYMENT = "BILL_PAYMENT"


class TransactionChannel(StrEnum):
    BRANCH = "BRANCH"
    ATM = "ATM"
    POS = "POS"
    ONLINE = "ONLINE"
    MOBILE = "MOBILE"


class TransactionStatus(StrEnum):
    PENDING = "PENDING"
    COMPLETED = "COMPLETED"
    FLAGGED = "FLAGGED"
    FROZEN = "FROZEN"
    REVERSED = "REVERSED"
    # Automatically held on arrival (simulated) until the customer or an analyst decides.
    HELD = "HELD"


class ChallengeStatus(StrEnum):
    """Simulated "Was this you?" customer confirmation."""

    PENDING = "PENDING"  # waiting for the customer
    CONFIRMED = "CONFIRMED"  # customer: "Yes, it was me" -> released
    REJECTED = "REJECTED"  # customer: "No, it wasn't me" -> blocked + case opened
    EXPIRED = "EXPIRED"  # no answer in time -> stays HELD for an analyst
    RELEASED = "RELEASED"  # analyst released the hold
    KEPT = "KEPT"  # analyst confirmed the hold


class RiskCategory(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class FraudPattern(StrEnum):
    """Ground-truth labels in synthetic data. Never used by the scoring engine as input."""

    NONE = "NONE"
    ACCOUNT_TAKEOVER = "ACCOUNT_TAKEOVER"
    UNUSUAL_TRANSFER = "UNUSUAL_TRANSFER"
    RAPID_REPEATED = "RAPID_REPEATED"
    NEW_BENEFICIARY = "NEW_BENEFICIARY"
    UNUSUAL_CARD_PURCHASE = "UNUSUAL_CARD_PURCHASE"
    UNUSUAL_LOCATION = "UNUSUAL_LOCATION"
    MONEY_MULE = "MONEY_MULE"


class AlertStatus(StrEnum):
    OPEN = "OPEN"
    UNDER_INVESTIGATION = "UNDER_INVESTIGATION"
    DISMISSED = "DISMISSED"
    CONFIRMED_FRAUD = "CONFIRMED_FRAUD"


class InvestigationStatus(StrEnum):
    OPEN = "OPEN"
    IN_PROGRESS = "IN_PROGRESS"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    CLOSED = "CLOSED"


class AgentExecutionStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


class EvidenceType(StrEnum):
    TRANSACTION = "TRANSACTION"
    RULE_HIT = "RULE_HIT"
    ML_SCORE = "ML_SCORE"
    BEHAVIOUR = "BEHAVIOUR"
    GRAPH = "GRAPH"
    DOCUMENT = "DOCUMENT"
    NOTE = "NOTE"


class ApprovalActionType(StrEnum):
    BLOCK_ACCOUNT = "BLOCK_ACCOUNT"
    FREEZE_TRANSACTION = "FREEZE_TRANSACTION"
    BLOCK_BENEFICIARY = "BLOCK_BENEFICIARY"
    BLOCK_CARD = "BLOCK_CARD"
    CLOSE_INVESTIGATION = "CLOSE_INVESTIGATION"


class ApprovalStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXECUTED = "EXECUTED"


class DocumentCategory(StrEnum):
    BANKING_POLICY = "BANKING_POLICY"
    FRAUD_PROCEDURE = "FRAUD_PROCEDURE"
    ACCOUNT_TAKEOVER = "ACCOUNT_TAKEOVER"
    CARD_FRAUD = "CARD_FRAUD"
    AML_KYC = "AML_KYC"
    COMPLIANCE = "COMPLIANCE"
    HISTORICAL_CASE = "HISTORICAL_CASE"
    PLAYBOOK = "PLAYBOOK"


class DocumentStatus(StrEnum):
    UPLOADED = "UPLOADED"
    PROCESSING = "PROCESSING"
    INDEXED = "INDEXED"
    FAILED = "FAILED"


class DocumentApprovalStatus(StrEnum):
    DRAFT = "DRAFT"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    ARCHIVED = "ARCHIVED"


class LoginOutcome(StrEnum):
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from ipaddress import IPv4Address, IPv6Address
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ml.config import RiskConfig
from models.enums import AlertStatus, RiskCategory, TransactionChannel, TransactionStatus, TransactionType
from schemas.common import ORMModel

ENTITY_ID = r"^[A-Za-z0-9\-]{1,36}$"


class RiskFactor(BaseModel):
    source: str
    code: str
    label: str
    points: float
    detail: str


class RiskAssessmentRead(BaseModel):
    transaction_id: str
    score: float
    category: RiskCategory
    rule_score: float
    ml_score: float | None
    anomaly_score: float | None
    factors: list[RiskFactor]
    triggered_rules: list[str]
    model_version: str | None
    config_version: int
    is_alert: bool
    basis: str = "blend"
    stored_score: float | None = None
    scored_at: datetime | None = None


class TransactionCreate(BaseModel):
    """Simulated ingestion. Nothing is sent to a banking system and no balance changes."""

    model_config = ConfigDict(extra="forbid")
    customer_id: str = Field(pattern=ENTITY_ID)
    account_id: str = Field(pattern=ENTITY_ID)
    card_id: str | None = Field(default=None, pattern=ENTITY_ID)
    merchant_id: str | None = Field(default=None, pattern=ENTITY_ID)
    beneficiary_id: str | None = Field(default=None, pattern=ENTITY_ID)
    transaction_type: TransactionType
    channel: TransactionChannel
    amount: Decimal = Field(gt=0, le=Decimal("1000000"), max_digits=12, decimal_places=2)
    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")
    occurred_at: datetime
    country: str = Field(pattern=r"^[A-Z]{2}$")
    city: str = Field(min_length=1, max_length=64)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    device_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9\-_:.]{1,64}$")
    ip_address: IPv4Address | IPv6Address | None = None
    description: str = Field(default="", max_length=255)

    @field_validator("occurred_at")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("occurred_at must include a timezone")
        return value


class IngestResponse(BaseModel):
    transaction_id: str
    status: TransactionStatus
    assessment: RiskAssessmentRead
    alert_id: str | None
    # Set when the transaction was automatically HELD and a customer confirmation was created.
    challenge_id: str | None = None


class AlertSummary(ORMModel):
    id: str
    transaction_id: str
    risk_score: float
    risk_category: RiskCategory
    status: AlertStatus
    triggered_rules: list[str]
    rule_score: float | None
    ml_score: float | None
    created_at: datetime
    updated_at: datetime
    customer_id: str | None = None
    amount: Decimal | None = None
    transaction_type: str | None = None
    occurred_at: datetime | None = None


class AlertDetail(AlertSummary):
    risk_factors: list[RiskFactor]
    anomaly_score: float | None
    model_version: str | None
    config_version: int | None
    transaction: dict[str, Any]
    history: list[dict[str, Any]]


class AlertStatusUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: AlertStatus
    comment: str = Field(default="", max_length=1000)


class RiskConfigRead(BaseModel):
    version: int
    config: RiskConfig
    created_at: datetime | None = None
    comment: str = ""


class RiskConfigUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    config: RiskConfig
    comment: str = Field(min_length=3, max_length=500)


class RuleInfo(BaseModel):
    code: str
    label: str
    description: str
    default_points: float
    default_params: dict[str, float]
    enabled: bool
    points: float
    params: dict[str, float]


class ModelInfo(BaseModel):
    version: str
    algorithm: str
    trained_at: datetime
    training_rows: int
    metrics: dict[str, Any]
    is_active: bool


class RiskSummary(BaseModel):
    scored_transactions: int
    by_category: dict[str, int]
    alerts_by_status: dict[str, int]
    alerts_total: int
    model_version: str | None
    config_version: int

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import BaseModel, Field, model_validator


class FraudInjection(BaseModel):
    """Number of victim customers per fraud scenario."""

    account_takeover: int = Field(default=6, ge=0)
    unusual_transfer: int = Field(default=6, ge=0)
    rapid_repeated: int = Field(default=6, ge=0)
    new_beneficiary: int = Field(default=6, ge=0)
    unusual_card_purchase: int = Field(default=6, ge=0)
    unusual_location: int = Field(default=6, ge=0)
    money_mule_rings: int = Field(default=2, ge=0)
    mules_per_ring: int = Field(default=4, ge=2)
    victims_per_ring: int = Field(default=5, ge=1)


class GeneratorConfig(BaseModel):
    """Same config + same seed => byte-identical dataset."""

    seed: int = 42
    num_customers: int = Field(default=200, ge=20, le=100_000)
    num_merchants: int = Field(default=120, ge=20)
    days: int = Field(default=90, ge=14, le=730)
    # Fixed anchor date, not "now", so output is reproducible.
    end_date: datetime = datetime(2026, 12, 1, tzinfo=UTC)
    fraud_window_days: int = Field(default=21, ge=1)
    fraud: FraudInjection = Field(default_factory=FraudInjection)

    @model_validator(mode="after")
    def _check(self) -> GeneratorConfig:
        if self.end_date.tzinfo is None:
            raise ValueError("end_date must be timezone-aware")
        if self.fraud_window_days >= self.days:
            raise ValueError("fraud_window_days must be smaller than days (history needed for baselines)")
        f = self.fraud
        needed = (
            f.account_takeover
            + f.unusual_transfer
            + f.rapid_repeated
            + f.new_beneficiary
            + f.unusual_card_purchase
            + f.unusual_location
            + f.money_mule_rings * (f.mules_per_ring + f.victims_per_ring)
        )
        if needed > self.num_customers // 2:
            raise ValueError(
                f"Fraud scenarios need {needed} customers; keep it at most half of num_customers"
            )
        return self

"""Validated risk-engine configuration (stored versioned in ``risk_engine_settings``)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ml.rules import RULES_BY_CODE


class RuleOverride(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    points: float | None = Field(default=None, ge=0, le=100)
    params: dict[str, float] = Field(default_factory=dict)


class RiskThresholds(BaseModel):
    """Lower bounds (inclusive) of each category. Below ``medium`` is LOW."""

    model_config = ConfigDict(extra="forbid")
    medium: float = Field(default=30, gt=0, lt=100)
    high: float = Field(default=60, gt=0, lt=100)
    critical: float = Field(default=80, gt=0, le=100)

    @model_validator(mode="after")
    def _ordered(self) -> RiskThresholds:
        if not self.medium < self.high < self.critical:
            raise ValueError("thresholds must satisfy medium < high < critical")
        return self


class BlendWeights(BaseModel):
    """Share of the final score taken from each component. Must sum to 1."""

    model_config = ConfigDict(extra="forbid")
    # Equal rule and ML shares: a confident model can alert on its own (max 45 + 10 anomaly),
    # and rules_floor keeps strong rule hits from being diluted. Chosen on a customer-grouped
    # holdout (see docs/fraud_detection.md).
    rules: float = Field(default=0.45, ge=0, le=1)
    ml: float = Field(default=0.45, ge=0, le=1)
    anomaly: float = Field(default=0.1, ge=0, le=1)

    @model_validator(mode="after")
    def _sum_to_one(self) -> BlendWeights:
        if abs(self.rules + self.ml + self.anomaly - 1.0) > 1e-6:
            raise ValueError("weights must sum to 1")
        if self.rules <= 0:
            raise ValueError("rules weight must be positive; deterministic rules are always part of the score")
        return self


class RiskConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    thresholds: RiskThresholds = Field(default_factory=RiskThresholds)
    alert_threshold: float = Field(default=50, gt=0, le=100)
    weights: BlendWeights = Field(default_factory=BlendWeights)
    # When true the final score is never below the rule score: the model can raise a score,
    # but cannot talk deterministic rules out of an alert.
    rules_floor: bool = True
    rules: dict[str, RuleOverride] = Field(default_factory=dict)

    @field_validator("rules")
    @classmethod
    def _known_rules(cls, value: dict[str, RuleOverride]) -> dict[str, RuleOverride]:
        for code, override in value.items():
            rule = RULES_BY_CODE.get(code)
            if rule is None:
                raise ValueError(f"unknown rule: {code}")
            unknown = set(override.params) - set(rule.params)
            if unknown:
                raise ValueError(f"unknown params for {code}: {sorted(unknown)}")
        return value

    def category(self, score: float) -> str:
        if score >= self.thresholds.critical:
            return "CRITICAL"
        if score >= self.thresholds.high:
            return "HIGH"
        if score >= self.thresholds.medium:
            return "MEDIUM"
        return "LOW"

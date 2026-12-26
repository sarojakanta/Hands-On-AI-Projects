"""Explainable risk scoring: deterministic rules + ML probability + anomaly score.

score = w_rules * rule_score + w_ml * 100 * P(fraud) + w_anomaly * 100 * anomaly
With ``rules_floor`` (default on): score = max(that blend, rule_score).

Every factor carries the points it contributes, and the points add up to the score, so an
analyst can see exactly why a transaction scored what it did. If no model is trained, the
score comes from rules alone. No LLM is involved at any point.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

from ml.config import RiskConfig
from ml.features import FEATURE_NAMES, to_vector
from ml.model import FraudModel
from ml.rules import evaluate_rules, rule_score

TOP_ML_FACTORS = 5

FEATURE_LABELS: dict[str, str] = {
    "amount_log": "Transaction amount",
    "amount_zscore": "Amount versus customer history",
    "amount_ratio_median": "Amount versus customer median",
    "amount_ratio_type_median": "Amount versus usual for this type",
    "amount_ratio_max": "Amount versus customer maximum",
    "history_count": "Length of customer history",
    "txn_count_1h": "Transactions in the last hour",
    "txn_count_24h": "Transactions in the last 24 hours",
    "same_merchant_count_1h": "Repeat payments to the merchant",
    "seconds_since_last_txn": "Time since previous transaction",
    "hour_of_day": "Time of day",
    "is_night": "Night-time transaction",
    "night_share_history": "Customer's night-time habit",
    "is_foreign": "Foreign location",
    "new_country": "New country for customer",
    "country_share_history": "How often the customer uses this country",
    "new_city": "New city for customer",
    "distance_from_last_km": "Distance from previous card use",
    "geo_speed_kmh": "Implied travel speed",
    "has_beneficiary": "Payment to a payee",
    "beneficiary_age_hours": "Age of the payee",
    "beneficiary_first_payment": "First payment to the payee",
    "beneficiary_foreign": "Foreign payee",
    "beneficiary_internal": "Payee holds an account at this bank",
    "has_merchant": "Merchant payment",
    "merchant_high_risk": "High-risk merchant",
    "merchant_first_use": "First use of the merchant",
    "is_digital": "Digital channel",
    "new_device": "New device",
    "new_ip": "New IP address",
    "device_shared_customers": "Device shared with other customers",
    "failed_logins_1h": "Recent failed logins",
    "inflow_6h_log": "Funds received in the last 6 hours",
    "pass_through_ratio": "Share of recent inflow sent out",
}


def feature_label(name: str) -> str:
    if name.startswith("type_"):
        return f"Transaction type {name[5:]}"
    if name.startswith("channel_"):
        return f"Channel {name[8:]}"
    return FEATURE_LABELS.get(name, name)


@dataclass
class RiskAssessment:
    score: float
    category: str
    rule_score: float
    ml_score: float | None
    anomaly_score: float | None
    factors: list[dict[str, Any]]
    triggered_rules: list[str]
    model_version: str | None
    config_version: int
    is_alert: bool
    basis: str = "blend"  # "blend" or "rules" (rule score won under rules_floor, or no model)
    features: dict[str, float] = field(default_factory=dict, repr=False)


def _r(value: float) -> float:
    return round(float(value), 2)


class RiskEngine:
    def __init__(self, config: RiskConfig, config_version: int, model: FraudModel | None = None) -> None:
        self.config = config
        self.config_version = config_version
        self.model = model

    def _weights(self) -> tuple[float, float, float]:
        w = self.config.weights
        if self.model is None:
            return 1.0, 0.0, 0.0  # rules only until a model is trained
        return w.rules, w.ml, w.anomaly

    def score_many(self, feature_rows: list[dict[str, float]]) -> list[RiskAssessment]:
        if not feature_rows:
            return []
        w_rules, w_ml, w_anom = self._weights()
        probs = anomalies = contribs = None
        if self.model is not None:
            X = np.array([to_vector(f) for f in feature_rows], dtype=np.float32)
            probs, anomalies = self.model.predict(X)
            contribs = self.model.contributions(X)

        results: list[RiskAssessment] = []
        for i, features in enumerate(feature_rows):
            hits = evaluate_rules(features, self.config.rules)
            r_score = rule_score(hits)
            factors: list[dict[str, Any]] = []

            rules_part = w_rules * r_score
            raw_total = sum(h.points for h in hits)
            for h in hits:
                share = h.points / raw_total if raw_total else 0.0
                factors.append({"source": "rule", "code": h.code, "label": h.label,
                                "points": _r(rules_part * share), "detail": h.detail})

            ml_score = anomaly = None
            total = rules_part
            if self.model is not None and probs is not None and anomalies is not None and contribs is not None:
                ml_score, anomaly = float(probs[i]), float(anomalies[i])
                ml_part = w_ml * 100 * ml_score
                total += ml_part + w_anom * 100 * anomaly
                factors.extend(self._ml_factors(contribs[i], features, ml_part, ml_score))
                if w_anom * 100 * anomaly >= 0.01:
                    factors.append({"source": "anomaly", "code": "ANOMALY", "label": "Unusual overall pattern",
                                    "points": _r(w_anom * 100 * anomaly),
                                    "detail": f"Isolation-forest anomaly score {anomaly:.2f} (0 = typical, 1 = most unusual)"})

            basis = "blend" if self.model is not None else "rules"
            if self.model is not None and self.config.rules_floor and r_score > total:
                # Rules alone are stronger than the blend: use the rule score and explain it by rules only.
                basis, total = "rules", r_score
                factors = [{"source": "rule", "code": h.code, "label": h.label,
                            "points": _r(r_score * (h.points / raw_total)), "detail": h.detail} for h in hits]
            score = _r(min(100.0, max(0.0, total)))
            factors.sort(key=lambda f: f["points"], reverse=True)
            results.append(RiskAssessment(
                score=score, category=self.config.category(score), rule_score=_r(r_score),
                ml_score=None if ml_score is None else round(ml_score, 4),
                anomaly_score=None if anomaly is None else round(anomaly, 4),
                factors=factors, triggered_rules=[h.code for h in hits],
                model_version=self.model.version if self.model else None, config_version=self.config_version,
                is_alert=score >= self.config.alert_threshold, basis=basis, features=features,
            ))
        return results

    @staticmethod
    def _ml_factors(contrib: np.ndarray, features: dict[str, float], ml_part: float,
                    probability: float) -> list[dict[str, Any]]:
        """Split the ML points across the features that pushed the probability up (TreeSHAP)."""
        if ml_part < 0.01:
            return []
        values = contrib[: len(FEATURE_NAMES)]
        positive = [(FEATURE_NAMES[j], float(v)) for j, v in enumerate(values) if v > 0]
        positive.sort(key=lambda kv: kv[1], reverse=True)
        total = sum(v for _, v in positive)
        if total <= 0:
            return [{"source": "ml", "code": "ML_BASELINE", "label": "Model baseline", "points": _r(ml_part),
                     "detail": f"Model fraud probability {probability:.1%}"}]
        out = []
        top = positive[:TOP_ML_FACTORS]
        for name, value in top:
            out.append({"source": "ml", "code": f"ML_{name.upper()}", "label": feature_label(name),
                        "points": _r(ml_part * value / total),
                        "detail": f"{feature_label(name)} = {features[name]:.4g} (model, P(fraud) {probability:.1%})"})
        rest = sum(v for _, v in positive[TOP_ML_FACTORS:])
        if rest > 0 and ml_part * rest / total >= 0.01:
            out.append({"source": "ml", "code": "ML_OTHER", "label": "Other model features",
                        "points": _r(ml_part * rest / total), "detail": f"{len(positive) - len(top)} smaller signals"})
        return out

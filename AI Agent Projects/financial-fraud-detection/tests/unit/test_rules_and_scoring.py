from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

from ml.config import RiskConfig, RuleOverride
from ml.features import FEATURE_NAMES
from ml.rules import DEFAULT_RULES, RULES_BY_CODE, evaluate_rules, rule_score
from ml.scoring import RiskEngine


def neutral(**overrides: float) -> dict[str, float]:
    f = {name: 0.0 for name in FEATURE_NAMES}
    f.update({"amount_log": math.log1p(50), "amount_ratio_median": 1.0, "amount_ratio_type_median": 1.0,
              "amount_ratio_max": 1.0, "history_count": 100.0, "seconds_since_last_txn": 86400.0,
              "hour_of_day": 12.0, "night_share_history": 0.0, "beneficiary_age_hours": 8760.0,
              "country_share_history": 1.0, "type_CARD_PURCHASE": 1.0, "channel_POS": 1.0})
    f.update(overrides)
    return f


TRIGGERS: dict[str, dict[str, float]] = {
    "R01_LARGE_VS_HISTORY": {"amount_zscore": 4.0, "amount_ratio_median": 8.0},
    "R02_VERY_LARGE_AMOUNT": {"amount_log": math.log1p(25_000)},
    "R03_VELOCITY": {"txn_count_1h": 6},
    "R04_REPEATED_MERCHANT": {"has_merchant": 1, "same_merchant_count_1h": 4},
    "R05_NEW_BENEFICIARY_LARGE": {"has_beneficiary": 1, "beneficiary_age_hours": 2, "amount_ratio_median": 4},
    "R06_FOREIGN_NEW_BENEFICIARY": {"beneficiary_foreign": 1, "beneficiary_first_payment": 1},
    "R07_IMPOSSIBLE_TRAVEL": {"geo_speed_kmh": 5000, "distance_from_last_km": 5000},
    "R08_NEW_COUNTRY": {"new_country": 1},
    "R09_HIGH_RISK_MERCHANT": {"merchant_high_risk": 1},
    "R10_UNUSUAL_HOUR": {"is_night": 1, "hour_of_day": 3},
    "R11_FAILED_LOGINS": {"failed_logins_1h": 4},
    "R12_NEW_DEVICE": {"new_device": 1},
    "R13_SHARED_DEVICE": {"device_shared_customers": 2},
    "R14_PASS_THROUGH": {"pass_through_ratio": 0.9, "inflow_6h_log": math.log1p(3000)},
    "R15_LARGE_WITHDRAWAL": {"type_WITHDRAWAL": 1, "type_CARD_PURCHASE": 0, "amount_ratio_type_median": 8},
}


def test_every_rule_has_a_trigger_case() -> None:
    assert set(TRIGGERS) == set(RULES_BY_CODE)


def test_neutral_transaction_triggers_nothing() -> None:
    assert evaluate_rules(neutral()) == []


@pytest.mark.parametrize("code", sorted(TRIGGERS))
def test_rule_fires_alone(code: str) -> None:
    hits = evaluate_rules(neutral(**TRIGGERS[code]))
    assert [h.code for h in hits] == [code]
    assert hits[0].points == RULES_BY_CODE[code].points and hits[0].detail


def test_rules_need_history_where_declared() -> None:
    assert evaluate_rules(neutral(history_count=2, **TRIGGERS["R01_LARGE_VS_HISTORY"])) == []
    assert evaluate_rules(neutral(history_count=2, new_device=1)) == []


def test_overrides_disable_reweight_and_retune() -> None:
    f = neutral(txn_count_1h=6)
    assert evaluate_rules(f, {"R03_VELOCITY": RuleOverride(enabled=False)}) == []
    assert evaluate_rules(f, {"R03_VELOCITY": RuleOverride(points=40)})[0].points == 40
    assert evaluate_rules(f, {"R03_VELOCITY": RuleOverride(params={"max_per_hour": 10})}) == []


def test_rule_score_is_capped() -> None:
    everything = neutral(**{k: v for t in TRIGGERS.values() for k, v in t.items()})
    hits = evaluate_rules(everything)
    assert sum(h.points for h in hits) > 100 and rule_score(hits) == 100


# ------------------------------------------------------------------ config
@pytest.mark.parametrize(
    "bad",
    [
        {"thresholds": {"medium": 60, "high": 50, "critical": 80}},
        {"weights": {"rules": 0.5, "ml": 0.5, "anomaly": 0.5}},
        {"weights": {"rules": 0.0, "ml": 0.9, "anomaly": 0.1}},
        {"rules": {"R99_MADE_UP": {}}},
        {"rules": {"R03_VELOCITY": {"params": {"not_a_param": 1}}}},
        {"rules": {"R03_VELOCITY": {"points": 500}}},
        {"alert_threshold": 0},
        {"unexpected": True},
    ],
)
def test_invalid_config_rejected(bad: dict) -> None:  # type: ignore[type-arg]
    with pytest.raises(ValidationError):
        RiskConfig.model_validate(bad)


def test_categories_follow_thresholds() -> None:
    c = RiskConfig()
    assert [c.category(s) for s in (0, 29.99, 30, 59.99, 60, 79.99, 80, 100)] == \
        ["LOW", "LOW", "MEDIUM", "MEDIUM", "HIGH", "HIGH", "CRITICAL", "CRITICAL"]


# ----------------------------------------------------------------- scoring
class FakeModel:
    """Stands in for FraudModel: fixed probability, anomaly and SHAP contributions."""

    version = "fake-1"

    def __init__(self, prob: float, anomaly: float) -> None:
        self.prob, self.anomaly = prob, anomaly

    def predict(self, X):  # type: ignore[no-untyped-def]
        return np.full(len(X), self.prob), np.full(len(X), self.anomaly)

    def contributions(self, X):  # type: ignore[no-untyped-def]
        c = np.zeros((len(X), len(FEATURE_NAMES) + 1))
        c[:, FEATURE_NAMES.index("new_device")] = 2.0
        c[:, FEATURE_NAMES.index("amount_zscore")] = 1.0
        c[:, FEATURE_NAMES.index("hour_of_day")] = -0.5  # negative contributions are not risk factors
        return c


def total_points(a) -> float:  # type: ignore[no-untyped-def]
    return round(sum(f["points"] for f in a.factors), 2)


def test_rules_only_without_model() -> None:
    a = RiskEngine(RiskConfig(), 1).score_many([neutral(**TRIGGERS["R07_IMPOSSIBLE_TRAVEL"], new_country=1)])[0]
    assert a.score == 50 and a.category == "MEDIUM" and a.is_alert and a.basis == "rules"
    assert a.ml_score is None and total_points(a) == a.score


def test_blend_points_add_up_and_include_model_factors() -> None:
    f = neutral(**TRIGGERS["R12_NEW_DEVICE"])
    a = RiskEngine(RiskConfig(), 3, FakeModel(0.9, 0.5)).score_many([f])[0]
    expected = 0.45 * 10 + 0.45 * 90 + 0.1 * 50
    assert a.score == pytest.approx(expected) and a.basis == "blend"
    assert abs(total_points(a) - a.score) <= 0.02
    ml = [x for x in a.factors if x["source"] == "ml"]
    assert ml[0]["code"] == "ML_NEW_DEVICE" and ml[0]["points"] == pytest.approx(40.5 * 2 / 3, abs=0.01)
    assert not any(x["code"] == "ML_HOUR_OF_DAY" for x in a.factors)
    assert a.model_version == "fake-1" and a.config_version == 3


def test_rules_floor_keeps_strong_rule_alerts() -> None:
    f = neutral(**TRIGGERS["R07_IMPOSSIBLE_TRAVEL"], **TRIGGERS["R11_FAILED_LOGINS"])  # rules = 60
    with_floor = RiskEngine(RiskConfig(), 1, FakeModel(0.01, 0.0)).score_many([f])[0]
    assert with_floor.score == 60 and with_floor.basis == "rules" and with_floor.is_alert
    assert all(x["source"] == "rule" for x in with_floor.factors) and total_points(with_floor) == 60
    no_floor = RiskEngine(RiskConfig(rules_floor=False), 1, FakeModel(0.01, 0.0)).score_many([f])[0]
    assert no_floor.score == pytest.approx(0.45 * 60 + 0.45 * 1) and not no_floor.is_alert


def test_score_is_bounded_and_deterministic() -> None:
    everything = neutral(**{k: v for t in TRIGGERS.values() for k, v in t.items()})
    engine = RiskEngine(RiskConfig(), 1, FakeModel(1.0, 1.0))
    a, b = engine.score_many([everything, everything])
    assert a.score == b.score == 100 and a.category == "CRITICAL"
    assert engine.score_many([]) == []


def test_scoring_code_does_not_use_llms() -> None:
    root = Path(__file__).resolve().parents[2] / "ml"
    source = " ".join(p.read_text(encoding="utf-8") for p in root.glob("*.py")).lower()
    for forbidden in ("langchain", "openai", "anthropic", "ollama", "groq", "from llm", "import llm"):
        assert forbidden not in source


def test_default_rule_catalogue_is_consistent() -> None:
    assert len({r.code for r in DEFAULT_RULES}) == len(DEFAULT_RULES)
    assert all(0 < r.points <= 100 for r in DEFAULT_RULES)

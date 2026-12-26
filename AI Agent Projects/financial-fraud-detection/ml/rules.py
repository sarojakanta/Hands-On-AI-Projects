"""Deterministic fraud rules.

Each rule reads point-in-time features only and returns a human-readable reason when it
fires. Points and thresholds are defaults; administrators override them through the versioned
risk configuration (``RiskConfig.rules``). Rule scoring never depends on an LLM.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

Features = Mapping[str, float]
Params = Mapping[str, float]


@dataclass(frozen=True)
class Rule:
    code: str
    label: str
    description: str
    points: float
    params: dict[str, float]
    check: Callable[[Features, Params], str | None]


@dataclass(frozen=True)
class RuleHit:
    code: str
    label: str
    points: float
    detail: str


def _large_amount(f: Features, p: Params) -> str | None:
    if f["history_count"] >= p["min_history"] and f["amount_zscore"] >= p["min_zscore"] \
            and f["amount_ratio_median"] >= p["min_ratio"]:
        return f"Amount is {f['amount_ratio_median']:.1f}x the customer's median ({f['amount_zscore']:.1f} std devs)"
    return None


def _very_large(f: Features, p: Params) -> str | None:
    import math

    amount = math.expm1(f["amount_log"])
    if f["type_DEPOSIT"] == 0 and amount >= p["min_amount"]:
        return f"Outgoing amount {amount:,.2f} exceeds {p['min_amount']:,.0f}"
    return None


def _velocity(f: Features, p: Params) -> str | None:
    if f["txn_count_1h"] >= p["max_per_hour"]:
        return f"{int(f['txn_count_1h'])} prior transactions in the last hour"
    return None


def _same_merchant(f: Features, p: Params) -> str | None:
    if f["has_merchant"] and f["same_merchant_count_1h"] >= p["min_repeats"]:
        return f"{int(f['same_merchant_count_1h'])} prior payments to the same merchant within an hour"
    return None


def _new_beneficiary(f: Features, p: Params) -> str | None:
    if f["has_beneficiary"] and f["beneficiary_age_hours"] < p["max_age_hours"] \
            and f["amount_ratio_median"] >= p["min_ratio"]:
        return (f"Payee added {f['beneficiary_age_hours']:.1f} h ago; amount is "
                f"{f['amount_ratio_median']:.1f}x the customer's median")
    return None


def _foreign_new_beneficiary(f: Features, p: Params) -> str | None:
    if f["beneficiary_foreign"] and f["beneficiary_first_payment"]:
        return "First payment to a payee in another country"
    return None


def _impossible_travel(f: Features, p: Params) -> str | None:
    if f["geo_speed_kmh"] >= p["min_speed_kmh"]:
        return (f"Card used {f['distance_from_last_km']:,.0f} km from the previous card-present transaction "
                f"(implied {f['geo_speed_kmh']:,.0f} km/h)")
    return None


def _new_country(f: Features, p: Params) -> str | None:
    if f["new_country"] and f["history_count"] >= p["min_history"]:
        return "First transaction in this foreign country"
    return None


def _high_risk_merchant(f: Features, p: Params) -> str | None:
    if f["merchant_high_risk"]:
        return "Merchant category is classed as high risk"
    return None


def _night(f: Features, p: Params) -> str | None:
    if f["is_night"] and f["history_count"] >= p["min_history"] and f["night_share_history"] <= p["max_night_share"]:
        return f"Transaction at {int(f['hour_of_day']):02d}:00; customer rarely transacts at night"
    return None


def _failed_logins(f: Features, p: Params) -> str | None:
    if f["failed_logins_1h"] >= p["min_failures"]:
        return f"{int(f['failed_logins_1h'])} failed logins in the hour before"
    return None


def _new_device(f: Features, p: Params) -> str | None:
    if f["new_device"] and f["history_count"] >= p["min_history"]:
        return "Digital transaction from a device not seen before for this customer"
    return None


def _shared_device(f: Features, p: Params) -> str | None:
    if f["device_shared_customers"] >= p["min_other_customers"]:
        return f"Device previously used by {int(f['device_shared_customers'])} other customer(s)"
    return None


def _pass_through(f: Features, p: Params) -> str | None:
    import math

    if f["type_DEPOSIT"] == 0 and f["pass_through_ratio"] >= p["min_ratio"] \
            and math.expm1(f["inflow_6h_log"]) >= p["min_inflow"]:
        return f"Sends out {f['pass_through_ratio']:.0%} of funds received in the last 6 hours"
    return None


def _large_withdrawal(f: Features, p: Params) -> str | None:
    if f["type_WITHDRAWAL"] and f["amount_ratio_type_median"] >= p["min_ratio"]:
        return f"Withdrawal is {f['amount_ratio_type_median']:.1f}x the customer's usual withdrawal"
    return None


DEFAULT_RULES: tuple[Rule, ...] = (
    Rule("R01_LARGE_VS_HISTORY", "Unusually large amount", "Amount far above the customer's history",
         25, {"min_history": 5, "min_zscore": 3.0, "min_ratio": 5.0}, _large_amount),
    Rule("R02_VERY_LARGE_AMOUNT", "Very large outgoing amount", "Absolute amount above a fixed limit",
         15, {"min_amount": 10_000}, _very_large),
    Rule("R03_VELOCITY", "High transaction velocity", "Many transactions within one hour",
         25, {"max_per_hour": 5}, _velocity),
    Rule("R04_REPEATED_MERCHANT", "Repeated merchant payments", "Repeated payments to one merchant in an hour",
         15, {"min_repeats": 3}, _same_merchant),
    Rule("R05_NEW_BENEFICIARY_LARGE", "Large payment to new payee", "Large payment to a recently added payee",
         30, {"max_age_hours": 24, "min_ratio": 3.0}, _new_beneficiary),
    Rule("R06_FOREIGN_NEW_BENEFICIARY", "First payment abroad", "First payment to a foreign payee",
         10, {}, _foreign_new_beneficiary),
    Rule("R07_IMPOSSIBLE_TRAVEL", "Impossible travel", "Card-present use implying unrealistic travel speed",
         35, {"min_speed_kmh": 900}, _impossible_travel),
    Rule("R08_NEW_COUNTRY", "New foreign country", "First activity in a foreign country",
         15, {"min_history": 5}, _new_country),
    Rule("R09_HIGH_RISK_MERCHANT", "High-risk merchant", "Merchant in a high-risk category",
         10, {}, _high_risk_merchant),
    Rule("R10_UNUSUAL_HOUR", "Unusual hour", "Night-time activity for a daytime customer",
         10, {"min_history": 5, "max_night_share": 0.05}, _night),
    Rule("R11_FAILED_LOGINS", "Failed logins before transaction", "Several failed logins shortly before",
         25, {"min_failures": 3}, _failed_logins),
    Rule("R12_NEW_DEVICE", "New device", "Digital transaction from an unseen device",
         10, {"min_history": 5}, _new_device),
    Rule("R13_SHARED_DEVICE", "Device shared across customers", "Device linked to other customers",
         20, {"min_other_customers": 1}, _shared_device),
    Rule("R14_PASS_THROUGH", "Rapid pass-through of funds", "Most of a recent inflow sent straight out",
         30, {"min_ratio": 0.5, "min_inflow": 500}, _pass_through),
    Rule("R15_LARGE_WITHDRAWAL", "Unusual withdrawal", "Withdrawal far above the usual size",
         15, {"min_ratio": 5.0}, _large_withdrawal),
)

RULES_BY_CODE: dict[str, Rule] = {r.code: r for r in DEFAULT_RULES}


def evaluate_rules(features: Features, overrides: Mapping[str, Any] | None = None) -> list[RuleHit]:
    """Run every enabled rule. ``overrides``: {code: {"enabled", "points", "params"}} (RuleOverride-like)."""
    hits: list[RuleHit] = []
    for rule in DEFAULT_RULES:
        override = (overrides or {}).get(rule.code)
        enabled = getattr(override, "enabled", True) if override is not None else True
        if not enabled:
            continue
        points = getattr(override, "points", None) if override is not None else None
        params = {**rule.params, **(getattr(override, "params", None) or {})} if override is not None else rule.params
        detail = rule.check(features, params)
        if detail is not None:
            hits.append(RuleHit(rule.code, rule.label, float(rule.points if points is None else points), detail))
    return hits


def rule_score(hits: list[RuleHit]) -> float:
    return min(100.0, sum(h.points for h in hits))

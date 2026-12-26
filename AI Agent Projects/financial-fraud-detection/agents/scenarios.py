"""Deterministic helpers that keep a small local LLM on track.

* ``scenario_hints`` ranks fraud scenarios from the triggered rules and graph findings, so the
  Investigation agent confirms or rejects a rule-based hypothesis instead of guessing (llama3.1 8B
  picked NEW_BENEFICIARY for a case with 3 failed logins + new device + new payee).
* ``available_information`` lists what the agents were actually given, so "missing information"
  items that are in fact present can be removed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ScenarioSignature:
    scenario: str
    anchors: frozenset[str]  # at least one must be present; worth 2 points each
    support: frozenset[str] = frozenset()  # worth 1 point each


# Order breaks ties: specific scenarios before generic ones.
SIGNATURES: tuple[ScenarioSignature, ...] = (
    ScenarioSignature("ACCOUNT_TAKEOVER", frozenset({"R11_FAILED_LOGINS"}),
                      frozenset({"R12_NEW_DEVICE", "R05_NEW_BENEFICIARY_LARGE", "R06_FOREIGN_NEW_BENEFICIARY",
                                 "R08_NEW_COUNTRY", "R10_UNUSUAL_HOUR"})),
    ScenarioSignature("MONEY_MULE", frozenset({"R14_PASS_THROUGH", "R13_SHARED_DEVICE", "graph:collector",
                                               "graph:shared_device", "graph:ring"}),
                      frozenset({"R05_NEW_BENEFICIARY_LARGE", "R06_FOREIGN_NEW_BENEFICIARY"})),
    ScenarioSignature("RAPID_REPEATED", frozenset({"R03_VELOCITY", "R04_REPEATED_MERCHANT"})),
    ScenarioSignature("UNUSUAL_CARD_PURCHASE", frozenset({"R07_IMPOSSIBLE_TRAVEL", "R09_HIGH_RISK_MERCHANT"}),
                      frozenset({"R08_NEW_COUNTRY", "R01_LARGE_VS_HISTORY"})),
    ScenarioSignature("UNUSUAL_LOCATION", frozenset({"R08_NEW_COUNTRY", "R07_IMPOSSIBLE_TRAVEL"})),
    ScenarioSignature("NEW_BENEFICIARY", frozenset({"R05_NEW_BENEFICIARY_LARGE", "R06_FOREIGN_NEW_BENEFICIARY"})),
    ScenarioSignature("UNUSUAL_TRANSFER", frozenset({"R01_LARGE_VS_HISTORY", "R02_VERY_LARGE_AMOUNT",
                                                     "R15_LARGE_WITHDRAWAL"})),
)


SIGNAL_LABELS = {"graph:collector": "money passed on to a payee used by other customers",
                 "graph:shared_device": "device or IP shared with other customers",
                 "graph:ring": "member of a detected mule ring"}


def graph_signals(suspicious: list[dict[str, Any]]) -> set[str]:
    out = set()
    for s in suspicious:
        kind = s.get("type", "")
        if kind in ("shared_collector", "many_payers_to_internal_account", "many_inbound_payers",
                    "funds_to_external_payee"):
            out.add("graph:collector")
        elif kind in ("shared_device", "shared_ip"):
            out.add("graph:shared_device")
        elif kind == "mule_ring":
            out.add("graph:ring")
    return out


def scenario_hints(triggered_rules: list[str], suspicious: list[dict[str, Any]] | None = None,
                   limit: int = 3) -> list[dict[str, Any]]:
    """[{scenario, score, matched}] best first; empty when no signature applies."""
    signals = set(triggered_rules) | graph_signals(suspicious or [])
    ranked = []
    for order, sig in enumerate(SIGNATURES):
        anchors, support = sig.anchors & signals, sig.support & signals
        if anchors:
            ranked.append((-(2 * len(anchors) + len(support)), order,
                           {"scenario": sig.scenario, "score": 2 * len(anchors) + len(support),
                            "matched": sorted(anchors | support)}))
    return [r[2] for r in sorted(ranked, key=lambda r: r[:2])[:limit]]


# Topic -> words that identify a "missing information" item about that topic.
TOPIC_WORDS: dict[str, tuple[str, ...]] = {
    "login history (24 h)": ("login",),
    "device information": ("device",),
    "customer transaction history and profile": ("transaction history", "spending pattern", "customer history",
                                                  "customer's history", "usual transactions", "profile"),
    "payee details": ("payee details", "beneficiary details", "payee information", "beneficiary information"),
    "relationships to other customers": ("relationship", "linked customers", "other customers"),
}


def available_information(state: dict[str, Any]) -> list[str]:
    f = state.get("findings") or {}
    beh = (f.get("customer_behaviour") or {}).get("deterministic") or {}
    out = []
    if beh.get("logins_24h") is not None and "customer_behaviour" in f:
        out.append("login history (24 h)")
    if state.get("case", {}).get("transaction", {}).get("device_id") or beh.get("profile", {}).get(
            "distinct_devices") is not None:
        out.append("device information")
    if beh.get("profile"):
        out.append("customer transaction history and profile")
    if state.get("case", {}).get("beneficiary"):
        out.append("payee details")
    if "knowledge_graph" in f:
        out.append("relationships to other customers")
    return out


def drop_known_missing(items: list[str], available: list[str]) -> tuple[list[str], list[str]]:
    """(kept, removed): 'missing' items about a topic the agent was actually given."""
    words = [w for topic in available for w in TOPIC_WORDS.get(topic, ())]
    kept, removed = [], []
    for item in items:
        low = item.lower()
        (removed if any(re.search(r"\b" + re.escape(w), low) for w in words) else kept).append(item)
    return kept, removed


def repeats(text: str, earlier: str) -> bool:
    """True when ``text`` is (nearly) a copy of a sentence block that appears in ``earlier``."""
    norm = lambda s: re.sub(r"\W+", " ", s.lower()).strip()  # noqa: E731
    t = norm(text)
    return len(t) > 40 and t in norm(earlier)

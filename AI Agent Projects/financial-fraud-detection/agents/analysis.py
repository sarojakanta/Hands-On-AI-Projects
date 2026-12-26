"""Transaction Analysis, Customer Behaviour and Fraud Risk agents.

Each agent first computes deterministic facts (these drive decisions), then asks the LLM for a
readable narrative (advisory). The Fraud Risk agent uses no LLM at all.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from agents.base import Agent, AgentResult, EvidenceItem
from agents.schemas import BehaviourAnalysis, TransactionAnalysis
from agents.tools import AgentTools
from orchestration.context import RunContext

RULE_CATEGORY = {
    "R01_LARGE_VS_HISTORY": "amount", "R02_VERY_LARGE_AMOUNT": "amount", "R03_VELOCITY": "frequency",
    "R04_REPEATED_MERCHANT": "rapid_succession", "R05_NEW_BENEFICIARY_LARGE": "new_beneficiary",
    "R06_FOREIGN_NEW_BENEFICIARY": "new_beneficiary", "R07_IMPOSSIBLE_TRAVEL": "location",
    "R08_NEW_COUNTRY": "location", "R09_HIGH_RISK_MERCHANT": "merchant", "R10_UNUSUAL_HOUR": "other",
    "R11_FAILED_LOGINS": "access", "R12_NEW_DEVICE": "device", "R13_SHARED_DEVICE": "device",
    "R14_PASS_THROUGH": "transfer", "R15_LARGE_WITHDRAWAL": "withdrawal",
}


def _when(txn: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(txn["occurred_at"])


def _mask(state: dict[str, Any]) -> tuple[str, ...]:
    name = state["case"].get("customer_name") or ""
    return tuple(p for p in [name, *name.split()] if len(p) >= 3)


class TransactionAnalysisAgent(Agent):
    name = "transaction_analysis"
    description = "Transaction-level anomalies: amount, frequency, payee, location, merchant, channel"
    uses_llm = True

    def run(self, state: dict[str, Any], ctx: RunContext) -> AgentResult:
        case, risk = state["case"], state["risk"]
        txn = case["transaction"]
        recent = AgentTools(ctx).recent_transactions(self.name, txn["customer_id"], _when(txn), hours=24)
        prior = [t for t in recent if t["occurred_at"] < txn["occurred_at"]]
        rule_hits = [f for f in risk["factors"] if f["source"] == "rule"]
        observations = [{"category": RULE_CATEGORY.get(f["code"], "other"), "description": f["detail"],
                         "rule": f["code"]} for f in rule_hits]
        home = (case.get("customer") or {}).get("home_country")
        if home and txn["country"] != home:
            observations.append({"category": "international", "description": f"Transaction in {txn['country']}, "
                                 f"customer's home country is {home}", "rule": None})
        facts = {"transaction": txn, "customer_home_country": home, "beneficiary": case.get("beneficiary"),
                 "risk_category": risk["category"], "rule_observations": observations,
                 "prior_24h": {"count": len(prior), "total_amount": round(sum(t["amount"] for t in prior), 2),
                               "last": [{k: t[k] for k in ("occurred_at", "transaction_type", "amount", "country",
                                                          "channel")} for t in prior[-8:]]}}
        parsed, usage, warnings = self.try_ask(
            ctx, TransactionAnalysis, facts=facts, mask_terms=_mask(state),
            untrusted=[("transaction description", case.get("description", ""))],
            role="You are the Transaction Analysis agent.",
            task="Describe what is unusual about this transaction and the 24 hours before it: amounts, frequency, "
                 "rapid repeats, new payees, locations, merchants, international activity, withdrawals and "
                 "transfers. Base each observation on the facts.",
            max_tokens=500,
            example={"summary": "<one or two sentences>",
                     "observations": [{"category": "amount|frequency|rapid_succession|new_beneficiary|location|"
                                                   "merchant|international|withdrawal|transfer|device|access|other",
                                       "description": "<what the facts show>"}],
                     "severity": "LOW|MEDIUM|HIGH|CRITICAL"})
        fallback = "; ".join(o["description"] for o in observations) or "No rule-based anomalies"
        findings = {"deterministic": {"observations": observations, "prior_24h": facts["prior_24h"],
                                      "severity": risk["category"]},
                    "llm": parsed.model_dump() if parsed else None, "summary": parsed.summary if parsed else fallback}
        evidence = [EvidenceItem("TRANSACTION", self.name, f"Transaction {txn['id']}", txn)]
        evidence += [EvidenceItem("RULE_HIT", f["code"], f["label"], f) for f in rule_hits]
        return AgentResult(findings, evidence, usage, warnings)


class CustomerBehaviourAgent(Agent):
    name = "customer_behaviour"
    description = "Compares the transaction with the customer's normal behaviour"
    uses_llm = True

    def run(self, state: dict[str, Any], ctx: RunContext) -> AgentResult:
        case, risk = state["case"], state["risk"]
        txn, f = case["transaction"], risk["features"]
        profile = AgentTools(ctx).customer_profile(self.name, txn["customer_id"], as_of=_when(txn))
        deviations: list[str] = []
        stats = (profile.get("amounts_by_type") or {}).get(txn["transaction_type"])
        if stats and stats["median"] > 0 and txn["amount"] >= 3 * stats["median"]:
            deviations.append(f"Amount {txn['amount']:,.2f} is {txn['amount'] / stats['median']:.1f}x the customer's "
                              f"median {txn['transaction_type']} ({stats['median']:,.2f})")
        if f.get("new_country"):
            deviations.append(f"First transaction in {txn['country']} (usual: {', '.join(profile['countries'])})")
        if f.get("is_night") and profile.get("night_share", 0) <= 0.05:
            deviations.append(f"Night-time activity; customer's night share is {profile.get('night_share', 0):.0%}")
        if f.get("new_device"):
            deviations.append("Device never used by this customer before")
        if f.get("has_beneficiary") and f.get("beneficiary_first_payment"):
            deviations.append(f"First payment to this payee (added {f['beneficiary_age_hours']:.1f} h before)")
        ratio = (profile.get("activity") or {}).get("count_change_ratio")
        if ratio and ratio >= 2:
            deviations.append(f"Activity in the last 7 days is {ratio}x the previous 30-day rate")
        failed = [e for e in profile.get("logins_24h", []) if e["outcome"] == "FAILED"]
        if failed:
            deviations.append(f"{len(failed)} failed login(s) in the 24 hours before")
        compact = {k: profile.get(k) for k in ("transaction_count", "amounts_by_type", "typical_hours", "night_share",
                                               "countries", "distinct_devices", "distinct_beneficiaries_paid",
                                               "beneficiaries_added_recent", "logins", "activity")}
        parsed, usage, warnings = self.try_ask(
            ctx, BehaviourAnalysis, mask_terms=_mask(state),
            facts={"transaction": txn, "profile": compact, "deviations": deviations},
            role="You are the Customer Behaviour agent.",
            task="Explain whether this transaction is consistent with the customer's history: normal amounts, "
                 "frequency, locations, payees, spending pattern, recent activity changes and login patterns.",
            max_tokens=500,
            example={"summary": "<one or two sentences>", "deviations": ["<a deviation shown by the facts>"],
                     "consistent_with_history": "true|false"})
        findings = {"deterministic": {"deviations": deviations, "profile": compact,
                                      "logins_24h": profile.get("logins_24h", [])},
                    "llm": parsed.model_dump() if parsed else None,
                    "summary": parsed.summary if parsed else ("; ".join(deviations) or "Consistent with history")}
        return AgentResult(findings, [EvidenceItem("BEHAVIOUR", self.name, "Customer behaviour profile",
                                                   {"deviations": deviations, "profile": compact})], usage, warnings)


class FraudRiskAgent(Agent):
    """Deterministic: reports the rules + ML score. No LLM is involved in the risk calculation."""

    name = "fraud_risk"
    description = "Deterministic rules and ML risk score with explanation"
    uses_llm = False

    def run(self, state: dict[str, Any], ctx: RunContext) -> AgentResult:
        risk = state["risk"]
        alert = state["case"].get("alert") or {}
        drift = None
        if alert.get("risk_score") is not None and abs(alert["risk_score"] - risk["score"]) >= 1:
            drift = (f"Stored alert score {alert['risk_score']} differs from the current score {risk['score']} "
                     "(model or configuration changed since scoring)")
        top = sorted(risk["factors"], key=lambda x: x["points"], reverse=True)[:8]
        findings = {"deterministic": {k: risk[k] for k in ("score", "category", "rule_score", "ml_score",
                                                           "anomaly_score", "basis", "model_version",
                                                           "config_version", "triggered_rules")}
                    | {"top_factors": top, "score_drift": drift},
                    "llm": None,
                    "summary": f"Risk score {risk['score']:.0f}/100 ({risk['category']}) from "
                               f"{'rules only' if risk['basis'] == 'rules' else 'rules + ML'}; "
                               f"{len(risk['triggered_rules'])} rule(s) fired."}
        return AgentResult(findings, [EvidenceItem("ML_SCORE", self.name, "Risk assessment",
                                                   findings["deterministic"])],
                           warnings=[drift] if drift else [])

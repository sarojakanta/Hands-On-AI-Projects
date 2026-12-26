"""Knowledge Graph, Investigation and Compliance agents."""

from __future__ import annotations

import re
from typing import Any

from agents.analysis import _mask
from agents.base import Agent, AgentResult, EvidenceItem, citation_warnings, sources_block
from agents.scenarios import SIGNAL_LABELS, available_information, drop_known_missing, repeats, scenario_hints
from agents.schemas import ComplianceReview, InvestigationAssessment
from agents.tools import AgentTools
from models.enums import DocumentCategory
from orchestration.context import RunContext
from security.policy_engine import PolicyViolation
from services.errors import ServiceError

INVESTIGATION_CATEGORIES = [DocumentCategory.FRAUD_PROCEDURE, DocumentCategory.ACCOUNT_TAKEOVER,
                            DocumentCategory.CARD_FRAUD, DocumentCategory.PLAYBOOK, DocumentCategory.HISTORICAL_CASE]
COMPLIANCE_CATEGORIES = [DocumentCategory.AML_KYC, DocumentCategory.COMPLIANCE, DocumentCategory.BANKING_POLICY]


def _search(agent: str, ctx: RunContext, query: str, categories: list[DocumentCategory],
            warnings: list[str]) -> list[dict[str, Any]]:
    """Knowledge search that degrades to 'no sources' (with a warning) instead of failing the agent."""
    try:
        return AgentTools(ctx).knowledge_search(agent, query, categories, top_k=4)
    except (PolicyViolation, ServiceError) as exc:
        warnings.append(f"Knowledge base unavailable for {agent}: {exc}")
        return []


def _source_evidence(agent: str, sources: list[dict[str, Any]]) -> list[EvidenceItem]:
    return [EvidenceItem("DOCUMENT", agent, f"[{s['source_id']}] {s['title']} v{s['version']}",
                         {"source_id": s["source_id"], "page": s.get("page"), "heading": s.get("heading"),
                          "score": s["score"], "excerpt": s["text"][:800]}, s.get("version_id")) for s in sources]


def _prior_summaries(state: dict[str, Any]) -> str:
    """Earlier agents' LLM narratives. Passed as untrusted text: they were derived from case data."""
    lines = []
    for agent in ("transaction_analysis", "customer_behaviour"):
        summary = (state["findings"].get(agent) or {}).get("summary")
        if summary:
            lines.append(f"{agent}: {summary}")
    return "\n".join(lines)


_UNKNOWN = re.compile(r"\b(unknown|not known|unclear|unverified|if any)\b", re.IGNORECASE)
# Statements that describe a satisfied condition, not a concern ("KYC status is VERIFIED [S1]").
_NOT_A_CONCERN = re.compile(r"\b(is verified|below the|not specified|not exceeded|does not exceed|is met)\b",
                            re.IGNORECASE)
_LAUNDERING = re.compile(r"money laundering|mule|pass-through|pass through", re.IGNORECASE)


def escalation_by_policy(scenario: str | None, hint: str | None,
                         sources: list[dict[str, Any]]) -> str | None:
    """Source id of a policy that requires escalation for this case, if any. Deterministic: suspected
    money mule activity plus a source that says to escalate suspected money laundering."""
    if "MONEY_MULE" not in (scenario, hint):
        return None
    for s in sources:
        if re.search(r"escalat", s["text"], re.IGNORECASE) and _LAUNDERING.search(s["text"]):
            return s["source_id"]
    return None


def split_concerns(concerns: list[str], valid_sources: set[str]) -> tuple[list[str], list[str]]:
    """(kept, unverified). A concern needs a valid [S#] citation and must not rest on an unknown fact
    (e.g. 'involves a bank employee (unknown) [S3]')."""
    kept, unverified = [], []
    for c in concerns:
        ids = set(re.findall(r"\bS\d+\b", c))
        ok = bool(ids) and ids <= valid_sources and not _UNKNOWN.search(c) and not _NOT_A_CONCERN.search(c)
        (kept if ok else unverified).append(c)
    return kept, unverified


class KnowledgeGraphAgent(Agent):
    name = "knowledge_graph"
    description = "Relationships between customers, accounts, payees, devices; shared links"
    uses_llm = False

    def run(self, state: dict[str, Any], ctx: RunContext) -> AgentResult:
        graph = AgentTools(ctx).related_entities(self.name, state["transaction_id"])
        summary = ("; ".join(s["detail"] for s in graph["suspicious"]) or
                   "No suspicious shared relationships, money paths or rings found.")
        subgraph = graph.get("subgraph") or {}
        findings = {"deterministic": {k: v for k, v in graph.items() if k != "subgraph"}, "llm": None,
                    "summary": summary}
        return AgentResult(findings, [EvidenceItem("GRAPH", self.name, "Entity network", {
            "suspicious": graph["suspicious"], "link_count": len(graph["links"]), "paths": graph.get("paths", []),
            "ring": graph.get("ring"), "subgraph": subgraph, "provider": graph.get("provider")})])


class InvestigationAgent(Agent):
    name = "investigation"
    description = "Correlates findings with policies and past cases; next steps and recommendations"
    uses_llm = True

    def run(self, state: dict[str, Any], ctx: RunContext) -> AgentResult:
        risk, findings, warnings = state["risk"], state["findings"], []
        labels = [f["label"] for f in risk["factors"] if f["source"] == "rule"]
        query = "Investigation steps for " + (", ".join(labels[:5]) if labels else "an unusual transaction")
        sources = _search(self.name, ctx, query, INVESTIGATION_CATEGORIES, warnings)
        facts = {
            "transaction": state["case"]["transaction"],
            "risk": {k: risk[k] for k in ("score", "category", "triggered_rules", "basis")},
            "top_risk_factors": [f"{x['label']}: {x['detail']}" for x in risk["factors"][:6]],
            "transaction_observations": (findings.get("transaction_analysis") or {}).get("deterministic", {})
            .get("observations", []),
            "behaviour_deviations": (findings.get("customer_behaviour") or {}).get("deterministic", {})
            .get("deviations", []),
            "relationships": (findings.get("knowledge_graph") or {}).get("deterministic", {}).get("suspicious", []),
            "unavailable_agents": state.get("failed", []),
        }
        hints = scenario_hints(risk.get("triggered_rules", []), facts["relationships"])
        available = available_information(state)
        facts["rule_based_scenario_hints"] = hints
        facts["information_available"] = available
        prior = _prior_summaries(state)
        rule_labels = {f.get("code"): f["label"] for f in risk["factors"] if f.get("code")}
        hypothesis = ""
        if hints:
            reasons = ", ".join(SIGNAL_LABELS.get(m) or rule_labels.get(m) or m for m in hints[0]["matched"])
            # In the task line, not only in the facts: llama3.1 8B ignored the hint when it sat in the JSON.
            hypothesis = (f" The rules point to {hints[0]['scenario']} because of: {reasons}. Set likely_scenario "
                          f"to {hints[0]['scenario']} unless a fact contradicts it; if you choose another scenario, "
                          "name that fact in the summary.")
        parsed, usage, llm_warnings = self.try_ask(
            ctx, InvestigationAssessment, facts=facts, mask_terms=_mask(state), max_tokens=600,
            untrusted=[("earlier agent summaries", prior), *sources_block(sources)],
            role="You are the Investigation agent. You correlate the other agents' findings.",
            task="Give an evidence-based assessment: the most likely scenario, key evidence, missing information, "
                 "next investigation steps (citing policy sources as [S1]) and any restrictive actions you "
                 "recommend for human approval." + hypothesis + " Do not list anything in information_available "
                 "as missing. Write your own summary in at most three sentences without repeating yourself; do "
                 "not copy the earlier agent summaries. Cite sources only as S1, S2, ...",
            example={"summary": "<two or three sentences>",
                     "likely_scenario": "ACCOUNT_TAKEOVER|UNUSUAL_TRANSFER|RAPID_REPEATED|NEW_BENEFICIARY|"
                                        "UNUSUAL_CARD_PURCHASE|UNUSUAL_LOCATION|MONEY_MULE|LEGITIMATE|UNKNOWN",
                     "confidence": "low|medium|high", "key_evidence": ["<a fact that supports the scenario>"],
                     "missing_information": ["<what is not known>"],
                     "next_steps": ["<an investigation step, with a source id in brackets if one applies>"],
                     "recommended_actions": [{"action_type": "FREEZE_TRANSACTION|BLOCK_CARD|BLOCK_BENEFICIARY|"
                                                             "BLOCK_ACCOUNT", "justification": "<why>"}],
                     "cited_sources": ["<source ids used>"]})
        warnings += llm_warnings
        result = None
        summary = ("Assessment unavailable (LLM); review the deterministic findings and policy sources. "
                   + "; ".join(facts["top_risk_factors"][:3]))
        if parsed is not None:
            text = " ".join([parsed.summary, *parsed.key_evidence, *parsed.next_steps, *parsed.missing_information])
            cited, cite_warnings = citation_warnings(parsed.cited_sources, sources, text, facts)
            warnings += cite_warnings
            missing, removed = drop_known_missing(parsed.missing_information, available)
            if removed:
                warnings.append(f"Removed 'missing information' that was in the case facts: {'; '.join(removed)[:200]}")
            if hints and parsed.likely_scenario != hints[0]["scenario"] and not (usage and usage.is_mock):
                warnings.append(f"LLM chose {parsed.likely_scenario}; the rule-based hint was {hints[0]['scenario']} "
                                f"({', '.join(hints[0]['matched'])}). Review which fits.")
            if repeats(parsed.summary, prior):
                warnings.append("Investigation summary repeats an earlier agent's summary")
            result = parsed.model_dump() | {"cited_sources": cited, "missing_information": missing}
            summary = parsed.summary
        findings_out = {"deterministic": {"query": query, "scenario_hints": hints,
                                          "information_available": available, "sources": [
            {k: s.get(k) for k in ("source_id", "document_id", "version_id", "title", "version", "page", "heading",
                                   "score", "injection_flags")} for s in sources]},
            "llm": result, "summary": summary}
        for s in sources:
            if s.get("injection_flags"):
                warnings.append(f"{s['source_id']} contains instruction-like text; treated as data only")
        return AgentResult(findings_out, _source_evidence(self.name, sources), usage, warnings)


class ComplianceAgent(Agent):
    name = "compliance"
    description = "Checks the case against AML/KYC and compliance policies (with sources)"
    uses_llm = True

    def should_run(self, state: dict[str, Any], ctx: RunContext) -> tuple[bool, str]:
        risk, txn = state["risk"], state["case"]["transaction"]
        reasons = []
        if risk["category"] in ("HIGH", "CRITICAL"):
            reasons.append(f"risk category {risk['category']}")
        if txn["amount"] >= ctx.settings.compliance_amount_threshold:
            reasons.append("amount at or above the configured compliance threshold")
        if (state["findings"].get("knowledge_graph") or {}).get("deterministic", {}).get("suspicious"):
            reasons.append("suspicious relationships")
        scenario = ((state["findings"].get("investigation") or {}).get("llm") or {}).get("likely_scenario")
        if scenario == "MONEY_MULE":
            reasons.append("suspected money mule activity")
        if (state["case"].get("customer") or {}).get("kyc_status") not in (None, "VERIFIED"):
            reasons.append("KYC status is not VERIFIED")
        return bool(reasons), ("; ".join(reasons) if reasons else "No compliance trigger (low risk, small amount)")

    def run(self, state: dict[str, Any], ctx: RunContext) -> AgentResult:
        warnings: list[str] = []
        txn, risk = state["case"]["transaction"], state["risk"]
        customer = state["case"].get("customer") or {}
        triggers = self.should_run(state, ctx)[1]
        sources = _search(self.name, ctx, "Escalation to compliance, money laundering, KYC checks and record keeping "
                                          f"for {triggers}", COMPLIANCE_CATEGORIES, warnings)
        deterministic = {
            "triggers": triggers,
            "kyc_status": customer.get("kyc_status"),
            "amount_at_or_above_threshold": txn["amount"] >= ctx.settings.compliance_amount_threshold,
            "configured_threshold": ctx.settings.compliance_amount_threshold,
            "sources": [{k: s.get(k) for k in ("source_id", "document_id", "version_id", "title", "version")}
                        for s in sources],
        }
        if not sources:
            warnings.append("No compliance policy documents available; the review relies on case facts only")
        facts = {"transaction": txn, "risk_category": risk["category"], "customer_kyc_status": customer.get(
            "kyc_status"), "deterministic_checks": deterministic,
            "investigation_summary_available": bool(state["findings"].get("investigation"))}
        parsed, usage, llm_warnings = self.try_ask(
            # 450: on CPU llama3.1 writes ~1-2 tokens/s; a 600-token ramble once ran past the 600 s timeout.
            ctx, ComplianceReview, facts=facts, mask_terms=_mask(state), max_tokens=450,
            untrusted=[("investigation summary", (state["findings"].get("investigation") or {}).get("summary", "")),
                       *sources_block(sources)],
            role="You are the Compliance agent. You check the case only against the policy sources provided.",
            task="List compliance concerns and workflow checks, each tied to a source id like S1. If no source "
                 "supports a requirement, do not state it. A concern must be a fact from the case that a source "
                 "says matters; do not list unknown facts or requirements that are already met as concerns. Say "
                 "whether escalation to compliance is required by the sources. Write your own short summary; do "
                 "not copy the investigation summary. At most 4 concerns and 4 checks.",
            example={"summary": "<one or two sentences>", "concerns": ["<a concern, with its source id in brackets>"],
                     "workflow_checks": [{"check": "<a requirement stated in a source>",
                                          "status": "met|not_met|unknown", "source": "<source id>"}],
                     "escalation_required": "true|false", "cited_sources": ["<source ids used>"]})
        warnings += llm_warnings
        if parsed is None:
            return AgentResult({"deterministic": deterministic, "llm": None,
                                "summary": f"Compliance review unavailable (LLM). Triggers: {triggers}"},
                               _source_evidence(self.name, sources), None, warnings)
        valid = {s["source_id"] for s in sources}
        checks = []
        for c in parsed.workflow_checks:
            if c.source not in valid:
                warnings.append(f"Workflow check without a valid policy source was marked unverified: {c.check[:80]}")
                checks.append(c.model_dump() | {"status": "unknown", "source": "", "unverified": True})
            else:
                checks.append(c.model_dump() | {"unverified": False})
        concerns, unverified = split_concerns(parsed.concerns, valid)
        if unverified:
            warnings.append(f"Compliance concerns without a policy source or based on unknown facts were moved to "
                            f"'unverified_concerns': {'; '.join(unverified)[:200]}")
        investigation_summary = (state["findings"].get("investigation") or {}).get("summary", "")
        if repeats(parsed.summary, investigation_summary + "\n" + _prior_summaries(state)):
            warnings.append("Compliance summary repeats an earlier agent's summary")
        text = " ".join([parsed.summary, *concerns, *(c.check for c in parsed.workflow_checks)])
        cited, cite_warnings = citation_warnings(parsed.cited_sources, sources, text, facts)
        warnings += cite_warnings
        if parsed.escalation_required and not cited:
            warnings.append("Escalation was suggested without a supporting policy source")
        inv = state["findings"].get("investigation") or {}
        hints = (inv.get("deterministic") or {}).get("scenario_hints") or []
        policy_source = escalation_by_policy((inv.get("llm") or {}).get("likely_scenario"),
                                             hints[0]["scenario"] if hints else None, sources)
        escalation = parsed.escalation_required
        if policy_source and not escalation:
            escalation = True
            warnings.append(f"Escalation set to required: suspected money mule activity and {policy_source} requires "
                            "escalating suspected money laundering (the LLM said not required)")
        deterministic["escalation_policy_source"] = policy_source
        result = parsed.model_dump() | {"workflow_checks": checks, "cited_sources": cited, "concerns": concerns,
                                        "unverified_concerns": unverified, "escalation_required": escalation}
        return AgentResult({"deterministic": deterministic, "llm": result, "summary": parsed.summary},
                           _source_evidence(self.name, sources), usage, warnings)

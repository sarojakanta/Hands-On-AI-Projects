"""Reporting agent and the action-proposal step.

The report is built deterministically (facts, timeline, evidence list, warnings); the LLM only
adds a narrative. If the LLM fails, the report is still complete, just without the narrative.

Action proposals: the LLM may suggest action *types*; the system decides whether they apply and
derives the *targets* from the case. A prompt-injected "block account ACC-X" cannot redirect an
action to another entity. Proposals are PENDING approval requests; nothing is executed.
"""

from __future__ import annotations

from typing import Any

from agents.analysis import _mask
from agents.base import Agent, AgentResult, TemplateCopyError
from agents.schemas import ReportNarrative
from agents.tools import AgentTools
from llm.types import LLMError
from models.enums import ApprovalActionType
from orchestration.context import RunContext

ACTION_TARGETS = {
    ApprovalActionType.FREEZE_TRANSACTION: ("TRANSACTION", "id"),
    ApprovalActionType.BLOCK_CARD: ("CARD", "card_id"),
    ApprovalActionType.BLOCK_BENEFICIARY: ("BENEFICIARY", "beneficiary_id"),
    ApprovalActionType.BLOCK_ACCOUNT: ("ACCOUNT", "account_id"),
}


def build_timeline(state: dict[str, Any]) -> list[dict[str, Any]]:
    case = state["case"]
    txn = case["transaction"]
    events: list[dict[str, Any]] = []
    for t in (state["findings"].get("transaction_analysis") or {}).get("deterministic", {}).get("prior_24h", {}).get(
            "last", []):
        events.append({"at": t["occurred_at"], "type": "transaction",
                       "detail": f"{t['transaction_type']} {t['amount']:,.2f} ({t['country']}, {t['channel']})"})
    for e in (state["findings"].get("customer_behaviour") or {}).get("deterministic", {}).get("logins_24h", []):
        events.append({"at": e["at"], "type": "login", "detail": f"Login {e['outcome']} from device {e['device_id']}"})
    if case.get("beneficiary"):
        events.append({"at": case["beneficiary"]["added_on"], "type": "payee_added",
                       "detail": f"Payee added ({case['beneficiary']['country']}, {case['beneficiary']['bank_name']})"})
    events.append({"at": txn["occurred_at"], "type": "alerted_transaction",
                   "detail": f"{txn['transaction_type']} {txn['amount']:,.2f} {txn['currency']} in {txn['city']}, "
                             f"{txn['country']}; risk {state['risk']['score']:.0f} ({state['risk']['category']})"})
    return sorted(events, key=lambda e: e["at"])[-40:]


class ReportingAgent(Agent):
    name = "reporting"
    description = "Investigation report: findings, evidence, timeline, recommendations"
    uses_llm = True

    def run(self, state: dict[str, Any], ctx: RunContext) -> AgentResult:
        f = state["findings"]
        risk = state["risk"]
        inv = (f.get("investigation") or {}).get("llm") or {}
        comp = (f.get("compliance") or {}).get("llm") or {}
        sections = {
            "transaction": (f.get("transaction_analysis") or {}).get("deterministic", {}).get("observations", []),
            "behaviour": (f.get("customer_behaviour") or {}).get("deterministic", {}).get("deviations", []),
            "risk": (f.get("fraud_risk") or {}).get("deterministic", {}),
            "relationships": (f.get("knowledge_graph") or {}).get("deterministic", {}).get("suspicious", []),
            "investigation": inv,
            "compliance": comp | {"triggered": "compliance" in f},
        }
        timeline = build_timeline(state)
        deterministic_summary = (
            f"Transaction {state['transaction_id']} scored {risk['score']:.0f}/100 ({risk['category']}). "
            f"{len(sections['transaction'])} transaction observation(s), {len(sections['behaviour'])} behaviour "
            f"deviation(s), {len(sections['relationships'])} suspicious relationship(s)."
            + (f" Agents unavailable: {', '.join(state['failed'])}." if state.get("failed") else ""))
        warnings: list[str] = []
        narrative: dict[str, Any] | None = None
        usage = None
        try:
            parsed, usage = self.ask(
                ctx, ReportNarrative, mask_terms=_mask(state), max_tokens=500,
                facts={"risk": {k: risk[k] for k in ("score", "category")}, "sections": sections,
                       "deterministic_summary": deterministic_summary},
                role="You are the Reporting agent. You write the analyst-facing summary.",
                task="Write an executive summary, key findings and analyst recommendations based only on the "
                     "sections. Keep citations such as [S1] that appear in the investigation section.",
                example={"executive_summary": "<three or four sentences>",
                         "key_findings": ["<a finding from the sections>"],
                         "analyst_recommendations": ["<a recommendation for the analyst>"]})
            narrative = parsed.model_dump()
        except TemplateCopyError:
            warnings.append("Report narrative discarded (the LLM copied the output template); deterministic "
                            "report only")
        except LLMError as exc:
            warnings.append(f"Report narrative unavailable ({exc.error_type}); deterministic report only")
        report = {
            "title": f"Fraud investigation report: {state['transaction_id']}",
            "executive_summary": (narrative or {}).get("executive_summary") or deterministic_summary,
            "deterministic_summary": deterministic_summary,
            "key_findings": (narrative or {}).get("key_findings", []),
            "analyst_recommendations": (narrative or {}).get("analyst_recommendations", []),
            "next_steps": inv.get("next_steps", []), "missing_information": inv.get("missing_information", []),
            "likely_scenario": inv.get("likely_scenario", "UNKNOWN"), "confidence": inv.get("confidence"),
            # Deterministic counterpart, shown next to the LLM's choice so a disagreement is visible.
            "rule_based_scenario": next(iter((f.get("investigation") or {}).get("deterministic", {})
                                             .get("scenario_hints") or []), {}).get("scenario"),
            "sections": sections, "timeline": timeline,
            "agents": {"completed": state.get("completed", []), "failed": state.get("failed", []),
                       "skipped": state.get("skipped", [])},
            "disclaimer": "AI-assisted draft. Risk scores are deterministic; narratives must be reviewed by an "
                          "analyst. No action has been executed.",
        }
        return AgentResult({"deterministic": {"timeline_events": len(timeline)}, "llm": narrative,
                            "summary": report["executive_summary"], "report": report}, [], usage, warnings)


class ActionProposalAgent(Agent):
    """Deterministic: turns recommendations into PENDING approval requests (PREPARE level only)."""

    name = "action_proposal"
    description = "Submits recommended restrictive actions to the human approval queue"
    uses_llm = False

    def should_run(self, state: dict[str, Any], ctx: RunContext) -> tuple[bool, str]:
        if state["risk"]["category"] not in ("HIGH", "CRITICAL"):
            return False, f"Risk category {state['risk']['category']}: restrictive actions are not proposed"
        if ctx.settings.max_proposed_actions == 0:
            return False, "Action proposals are disabled (MAX_PROPOSED_ACTIONS=0)"
        return True, ""

    def run(self, state: dict[str, Any], ctx: RunContext) -> AgentResult:
        txn, risk = state["case"]["transaction"], state["risk"]
        inv = (state["findings"].get("investigation") or {}).get("llm") or {}
        suggested = [(ApprovalActionType(a["action_type"]), a["justification"]) for a in
                     inv.get("recommended_actions", [])]
        if not suggested and risk["category"] == "CRITICAL":
            suggested = [(ApprovalActionType.FREEZE_TRANSACTION,
                          f"Critical risk score {risk['score']:.0f}; hold pending analyst review")]
        tools, proposals, warnings, seen = AgentTools(ctx), [], [], set()
        for action, justification in suggested:
            target_type, field = ACTION_TARGETS[action]
            target = txn.get(field)
            if not target:
                warnings.append(f"{action.value} suggested but not applicable to this transaction (no {field})")
                continue
            if action in seen or len(proposals) >= ctx.settings.max_proposed_actions:
                continue
            seen.add(action)
            request, created = tools.propose_action(
                self.name, action, target_type, target,
                justification=f"{justification} (risk {risk['score']:.0f}, {risk['category']})",
                details={"transaction_id": txn["id"], "risk_score": risk["score"], "proposed_by": "agents",
                         "simulated": True})
            proposals.append({"approval_id": request.id, "action_type": action.value, "target_type": target_type,
                              "target_id": target, "status": request.status.value, "created": created})
        return AgentResult({"deterministic": {"proposals": proposals}, "llm": None,
                            "summary": f"{sum(p['created'] for p in proposals)} new approval request(s); "
                                       f"{len(proposals)} in total"}, [], None, warnings)

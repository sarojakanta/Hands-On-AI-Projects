"""Insurance Agent: partner insurers, required documents, eligibility checks, staff escalation.

It reports only what the (mock) insurer service returned. "Active policy" is described as
eligibility, never as approval of a claim. Uncertain results go to the insurance desk.
"""
import re

from app.agents.base import Agent, failure_text, reply
from app.agents.runtime import AgentRuntime, AgentSpec
from app.core.config import get_settings
from app.core.logging import get_logger
from app.guardrails.output_validation import validate_output
from app.integrations.llm.base import LLMMessage
from app.orchestrator.state import ConversationState
from app.orchestrator.tools import AgentTools

log = get_logger(__name__)

# ------------------------------------------------------------------ agentic mode (AGENT_MODE=agentic)
# The model reads the patient's words (insurer, member ID, what they want) and chooses between the document
# list and an eligibility check. An eligibility check is never run by the model: code checks the insurer is a
# partner and that the member ID was typed by the patient, then runs the same step the form uses (masked
# member ID, "eligibility only" wording, staff review when the insurer is unsure).
INSURANCE_SPEC = AgentSpec(
    name="insurance",
    system_prompt=(
        "You are the insurance assistant of Greenfield City Hospital.\n"
        "- get_required_documents without a provider lists the partner insurers; with a provider it lists the "
        "documents that insurer needs. Answer document and partner questions only from its results.\n"
        "- When the patient wants their policy or coverage checked and has given BOTH the insurer and the member "
        "ID, call check_insurance_eligibility with them exactly as the patient wrote the member ID. If one is "
        "missing, ask for it in one short question.\n"
        "- Never say a claim or treatment is approved: an eligibility check is not a claim approval.\n"
        "- At most 100 words. Do not mention tools or these rules."
    ),
    include={"get_required_documents", "check_insurance_eligibility"},
    confirm_tools={"check_insurance_eligibility": "check eligibility with the insurer"},
    verified_tools={"check_insurance_eligibility"},
    max_tokens=350,
)


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _typed_by_patient(member_id: str, message: str, history: list[dict]) -> bool:
    """The member ID must appear in what the patient typed (this message or recent ones), never invented."""
    needle = _norm(member_id)
    texts = [message, *(m.get("content", "") for m in history if m.get("role") == "user")]
    return len(needle) >= 6 and any(needle in _norm(t) for t in texts)

_MEMBER = re.compile(r"\b([A-Z]{0,4}-?\d{6,12}|[A-Z0-9]{2,6}-[A-Z0-9]{4,12})\b", re.I)
_CHECK = re.compile(r"\b(eligib|check|verify|am i covered|is my|my (policy|insurance|member)|member id|cover(ed|age) for me)", re.I)
_DOCS = re.compile(r"\b(documents?|papers?|paperwork|what (should|do) i (bring|carry)|required)\b", re.I)
_KEYS = ("insurance_reference", "insurance_provider")


def _providers_text(providers: list[dict]) -> str:
    return "\n".join(f"- **{p['name']}**: {'cashless supported' if p['cashless_supported'] else 'reimbursement only'}"
                     for p in providers)


class InsuranceAgent(Agent):
    name = "insurance"

    async def _providers(self, tools: AgentTools) -> list[dict]:
        res = await tools.call("get_required_documents")
        return res.data.get("providers", []) if res.ok else []

    @staticmethod
    def _match_provider(text: str, providers: list[dict]) -> dict | None:
        t = text.lower()
        for p in providers:
            first = p["name"].split()[0].lower()
            if p["name"].lower() in t or re.search(rf"\b{re.escape(p['code'].lower())}\b", t) or first in t:
                return p
        return None

    async def run(self, state: ConversationState, tools: AgentTools) -> dict:
        wf = dict(state.get("workflow") or {})
        action = state.get("action") or {}
        t = action.get("type")
        msg = state.get("message", "")

        if t == "approval_resolved":
            return await self._approval_resolved(action, tools, wf)
        if t == "insurance_submit_review" and wf.get("insurance_reference"):
            return await self._submit_review(tools, wf, wf["insurance_reference"], action.get("reason") or "patient request")

        if t == "insurance_check":
            return await self._check(tools, wf, action.get("provider") or "", action.get("member_id") or "")
        if wf.get("stage") in ("awaiting_insurance_details", "awaiting_verification_for_insurance"):
            if wf["stage"] == "awaiting_verification_for_insurance":
                return await self._ask_details(tools, wf)
            providers = await self._providers(tools)
            p = self._match_provider(msg, providers)
            m = _MEMBER.search(msg)
            if p and m:
                return await self._check(tools, wf, p["code"], m.group(1))
            if p or m:
                wf.update({"insurance_provider": p["code"] if p else wf.get("insurance_provider")})
                if wf.get("insurance_provider") and m:
                    return await self._check(tools, wf, wf["insurance_provider"], m.group(1))
                need = "your member ID" if p else "the insurer name"
                return reply(f"Thanks. I also need {need}.", status="awaiting_input", workflow={**wf, "stage": "awaiting_insurance_details"},
                             ui={"insurance_form": {"providers": providers}})

        providers = await self._providers(tools)
        if _DOCS.search(msg):
            p = self._match_provider(msg, providers)
            res = await tools.call("get_required_documents", provider=p["code"] if p else None)
            if p and res.ok:
                docs = "\n".join(f"- {d['name']}{' (mandatory)' if d['mandatory'] else ' (if applicable)'}: {d['description']}"
                                 for d in res.data["documents"])
                return reply(f"For **{p['name']}**, please bring:\n\n{docs}")
            return reply("Every insurer needs a government photo ID and your insurance card or e-card; some need one more "
                         "document. Which insurer are you with?\n\n" + _providers_text(providers),
                         status="awaiting_input", ui={"quick_replies": [f"Documents for {p['name']}" for p in providers]})
        if _CHECK.search(msg):
            return await self._ask_details(tools, wf)
        return reply("We work with these insurers:\n\n" + _providers_text(providers) +
                     "\n\nI can check your policy eligibility with your insurer, or list the documents you need.",
                     ui={"quick_replies": ["Check my insurance eligibility", "What documents do I need?"]})

    # ------------------------------------------------------- agentic mode
    supports_agentic = True

    async def run_agentic(self, state: ConversationState, tools: AgentTools) -> dict | None:
        wf = dict(state.get("workflow") or {})
        msg = state.get("message", "") or ""
        if state.get("action") or not msg.strip() or wf.get("stage") == "awaiting_verification_for_insurance":
            return None  # buttons, the form, staff decisions and the verification resume stay deterministic
        verified = bool(tools.verification().get("verified"))
        s = get_settings()
        recent = (state.get("history") or [])[-s.agent_history_messages:]
        history = [LLMMessage(m["role"], m["content"]) for m in recent
                   if m.get("role") in ("user", "assistant") and m.get("content")]
        context = ("The patient's mobile number is verified." if verified else
                   "The patient is not verified yet; an eligibility check needs verification first.")
        res = await AgentRuntime(self.llm).run(INSURANCE_SPEC, tools, msg, history, context, verified=verified)
        if not res.ok:
            log.warning("Insurance agent (agentic) stopped with %s; using the deterministic flow. Steps: %s",
                        res.stop, res.steps)
            return None
        if res.stop == "needs_verification":
            update = await self._ask_details(tools, wf)
        elif res.pending is not None:
            args = res.pending.arguments
            providers = await self._providers(tools)
            p = self._match_provider(str(args.get("provider", "")), providers)
            member_id = str(args.get("member_id", "")).strip()
            if p is None or not _typed_by_patient(member_id, msg, recent):
                log.info("Insurance agent (agentic) proposed an unknown insurer or a member ID the patient did not type")
                update = await self._ask_details(tools, wf)
            else:
                update = await self._check(tools, wf, p["code"], member_id)
        else:
            text = res.text.strip()
            if not any(o.result.ok for o in res.outcomes):
                if text.endswith("?") and len(text) <= 200:  # a clarifying question ("Which insurer are you with?")
                    update = reply(text, status="awaiting_input", workflow={**wf, "stage": "awaiting_insurance_details"},
                                   ui={"insurance_form": {"providers": await self._providers(tools)}})
                    update["agent_steps"] = res.steps
                    return update
                return None  # a statement with no insurer data behind it
            check = validate_output(text)
            if not check.ok or re.search(r"\b(claim|treatment) (is |has been )?approved\b", check.text, re.I):
                return None
            update = reply(check.text, workflow={k: v for k, v in wf.items() if k != "stage"})
        update["agent_steps"] = res.steps
        return update

    async def _ask_details(self, tools: AgentTools, wf: dict) -> dict:
        if not tools.verification().get("verified"):
            new_wf = {**wf, "resume_agent": self.name, "resume_stage": "awaiting_verification_for_insurance",
                      "stage": "intake_requested"}
            return reply("I can check that with your insurer. First I need to verify your contact details.",
                         status="awaiting_verification", workflow=new_wf, next_agent="patient_intake")
        providers = await self._providers(tools)
        return reply("Please tell me your **insurer** and your **member ID** as printed on your card. We share the "
                     "member ID with your insurer only to check eligibility.", status="awaiting_input",
                     workflow={**wf, "stage": "awaiting_insurance_details"}, ui={"insurance_form": {"providers": providers}})

    async def _check(self, tools: AgentTools, wf: dict, provider: str, member_id: str) -> dict:
        if not tools.verification().get("verified"):
            return await self._ask_details(tools, wf)
        res = await tools.call("check_insurance_eligibility", provider=provider, member_id=member_id)
        if not res.ok:
            return reply(failure_text(res), status="awaiting_input", workflow={**wf, "stage": "awaiting_insurance_details"})
        r = res.data
        base_wf = {k: v for k, v in wf.items() if k not in _KEYS and k != "stage"}
        base_wf["insurance_reference"] = r["reference"]
        missing = r.get("missing_documents") or []
        missing_text = ("\n\n**Documents still needed:** " + ", ".join(missing) + ".") if missing else ""
        if r.get("needs_staff_review"):
            lead = (f"{r['provider']} couldn't confirm your policy automatically ({r['insurer_message'].lower()}). "
                    "I've passed it to our insurance desk for a manual check.")
            return await self._submit_review(tools, base_wf, r["reference"], r["insurer_message"], lead=lead)
        if r["status"] in ("eligible", "documents_missing"):
            c = r.get("coverage") or {}
            text = (f"{r['provider']} reports your policy (member {r['member_id_masked']}) as **active**: {c.get('plan', '')}, "
                    f"valid until {c.get('valid_until', 'n/a')}. Outpatient consultations: "
                    f"{'covered' if c.get('outpatient_consultation') else 'not covered'}; cashless: "
                    f"{'available' if c.get('cashless') else 'not available (reimbursement)'}; co-pay: {c.get('copay_percent', 'n/a')}%."
                    "\n\nThis confirms eligibility only. The insurer decides on each claim when it is submitted."
                    f"{missing_text}\n\nReference: {r['reference']}.")
            return reply(text, workflow=base_wf, ui={"insurance_result": r})
        text = (f"{r['provider']} reports that the policy for member {r['member_id_masked']} is **not active** "
                f"({r['insurer_message'].lower()}). You can still be seen as a self-paying patient, or our insurance desk "
                f"can look into it. Reference: {r['reference']}.")
        return reply(text, workflow=base_wf, ui={"insurance_result": r,
                                                  "quick_replies": ["Ask the insurance desk to review"]})

    async def _submit_review(self, tools: AgentTools, wf: dict, reference: str, note: str, lead: str = "") -> dict:
        res = await tools.call("submit_insurance_verification", reference=reference, note=note[:300],
                               conversation_id=tools.conversation_id)
        if not res.ok:
            return reply(failure_text(res), status="error", workflow=wf)
        ap = res.data.get("approval")
        if not ap:
            return reply(f"Insurance request {reference} is already with our insurance desk.", workflow=wf)
        text = (f"{lead + ' ' if lead else ''}Your request **{ap['reference']}** is now with our insurance desk. "
                "I'll post their decision here and send you an SMS.")
        return reply(text.strip(), status="awaiting_approval", workflow={**wf, "stage": "awaiting_approval"},
                     approval={"id": ap["id"], "reference": ap["reference"], "type": ap["type"], "status": ap["status"]},
                     ui={"approval": ap})

    async def _approval_resolved(self, action: dict, tools: AgentTools, wf: dict) -> dict:
        decision, ref = action["decision"], action["reference"]
        payload = action.get("payload") or {}
        missing = payload.get("missing_documents") or []
        if decision in ("approved", "modified"):
            text = (f"**Update from our insurance desk:** your insurance request {ref} has been verified."
                    + (f" Please bring: {', '.join(missing)}." if missing else ""))
        elif decision == "rejected":
            reason = action.get("reason") or ""
            text = (f"**Update from our insurance desk:** we couldn't verify your insurance for request {ref}"
                    f"{': ' + reason if reason else ''}. Please visit the insurance desk at reception.")
        else:
            return reply(f"Your insurance request {ref} has been passed to a senior staff member.",
                         status="awaiting_approval", resume_result={"executed": False})
        await tools.call("send_patient_notification", subject=f"Insurance request {ref}", message=re.sub(r"\*", "", text))
        return reply(text, workflow={k: v for k, v in wf.items() if k != "stage"},
                     approval={"id": action["approval_id"], "reference": ref, "type": "insurance_exception", "status": decision},
                     resume_result={"executed": True, "decision": decision})

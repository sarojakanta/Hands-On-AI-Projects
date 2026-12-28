"""Escalation Agent: human handoff, complaints, emergencies, unanswered questions, ticket status."""
import re

from app.agents.base import Agent, failure_text, reply
from app.guardrails.medical_safety import emergency_message
from app.orchestrator.routing import is_no
from app.orchestrator.state import ConversationState
from app.orchestrator.tools import AgentTools

_TICKET = re.compile(r"\bSUP-[A-Z0-9]{6}\b", re.I)


class EscalationAgent(Agent):
    name = "escalation"

    async def emergency(self, state: ConversationState, tools: AgentTools) -> dict:
        """Guidance is produced first and returned even if ticket creation fails: urgent care is never delayed."""
        text = emergency_message()
        res = await tools.call("create_support_ticket", category="emergency", priority="critical",
                               subject="Possible emergency reported in chat",
                               description=state.get("message", "")[:1000],
                               conversation_id=tools.conversation_id)
        handoff = None
        if res.ok:
            handoff = {"ticket_reference": res.data["ticket"]["reference"], "status": "open", "priority": "critical"}
        return reply(text, status="escalated", handoff=handoff, ui={"emergency": True},
                     flags={**state.get("flags", {}), "emergency": True})

    async def run(self, state: ConversationState, tools: AgentTools) -> dict:
        wf = dict(state.get("workflow") or {})
        action = state.get("action") or {}
        msg = state.get("message", "")
        intent = state.get("intent")

        if action.get("type") == "approval_resolved":
            return await self._answer_review_resolved(action, tools, wf)

        ref = _TICKET.search(msg)
        if intent == "ticket_status" or ref:
            if not ref:
                return reply("Please share your ticket reference (it looks like SUP-XXXXXX).", status="awaiting_input")
            res = await tools.call("get_ticket_status", reference=ref.group(0).upper())
            if not res.ok:
                return reply("I couldn't find that ticket for this conversation.", status="completed")
            tk = res.data["ticket"]
            note = f" Staff note: {tk['resolution_note']}" if tk.get("resolution_note") else ""
            return reply(f"Ticket **{tk['reference']}** ({tk['subject']}) is **{tk['status']}**.{note}")

        # after the RAG agent could not answer: patient accepts handoff
        if wf.get("stage") == "offered_handoff":
            if is_no(msg):
                return reply("No problem. Is there anything else I can help with?",
                             workflow={k: v for k, v in wf.items() if k not in ("stage", "unanswered_question")})
            question = wf.get("unanswered_question") or msg
            res = await tools.call("create_approval_request", type="answer_review",
                                   summary="Visitor question the assistant could not verify",
                                   payload={"question": question[:500]}, priority="normal",
                                   conversation_id=tools.conversation_id)
            if not res.ok:
                return reply(failure_text(res), status="error")
            ap = res.data["approval"]
            return reply(f"I've passed your question to our hospital staff (request **{ap['reference']}**). Their reply "
                         "will appear here in this conversation.", status="awaiting_approval",
                         workflow={k: v for k, v in wf.items() if k not in ("stage", "unanswered_question")},
                         approval={"id": ap["id"], "reference": ap["reference"], "type": ap["type"], "status": ap["status"]},
                         ui={"approval": ap})

        category = "complaint" if intent == "complaint" else ("records" if state.get("flags", {}).get("records_request")
                                                               else "handoff")
        priority = "high" if category == "complaint" else "normal"
        subject = {"complaint": "Patient complaint", "records": "Request for protected records",
                   "handoff": "Visitor asked to speak with staff"}[category]
        res = await tools.call("create_support_ticket", category=category, priority=priority, subject=subject,
                               description=(action.get("reason") or msg)[:1000], conversation_id=tools.conversation_id)
        if not res.ok:
            return reply(failure_text(res), status="error")
        tk = res.data["ticket"]
        lead = ("I'm sorry about your experience. " if category == "complaint" else "")
        text = (f"{lead}I've passed this to our hospital staff. Your ticket reference is **{tk['reference']}**. "
                "A staff member will follow up during working hours (Monday to Saturday, 08:00-20:00). "
                "For anything urgent, call +91-80-5550-0000.")
        return reply(text, status="escalated",
                     handoff={"ticket_reference": tk["reference"], "status": tk["status"], "priority": tk["priority"]},
                     ui={"ticket": tk})

    async def _answer_review_resolved(self, action: dict, tools: AgentTools, wf: dict) -> dict:
        decision, ref = action["decision"], action["reference"]
        payload = action.get("payload") or {}
        answer = (payload.get("answer") or action.get("reason") or "").strip()
        state_ap = {"id": action["approval_id"], "reference": ref, "type": "answer_review", "status": decision}
        if decision in ("approved", "modified") and answer:
            text = f"**Reply from hospital staff** (request {ref}): {answer}"
        elif decision == "rejected":
            text = (f"Hospital staff reviewed your question (request {ref}) but couldn't answer it here"
                    f"{': ' + answer if answer else ''}. Please call +91-80-5550-0000.")
        else:
            return reply(f"Your question {ref} has been passed to a senior staff member.", status="awaiting_approval",
                         resume_result={"executed": False})
        return reply(text, approval=state_ap, resume_result={"executed": True})

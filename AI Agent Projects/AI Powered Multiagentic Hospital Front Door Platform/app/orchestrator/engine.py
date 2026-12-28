"""Orchestrator: runs the LangGraph workflow per chat turn, persists state, resumes approved workflows."""
from typing import Any

from app.agents.appointment import AppointmentAgent
from app.agents.escalation import EscalationAgent
from app.agents.followup import FollowupAgent
from app.agents.hospital_rag import HospitalRagAgent
from app.agents.insurance import InsuranceAgent
from app.agents.patient_intake import PatientIntakeAgent
from app.agents.runtime import agentic_enabled
from app.core.config import get_settings
from app.core.errors import Conflict
from app.core.logging import get_logger
from app.database.session import session_scope
from app.integrations.llm.manager import LLMManager
from app.mcp.client import MCPClient
from app.orchestrator.graph import build_graph
from app.orchestrator.state import initial_state, persisted_view
from app.orchestrator.tools import SystemGrant, ToolGateway
from app.security.audit import audit
from app.security.authorization import Principal
from app.services.approval_service import ApprovalService, approval_out
from app.services.conversation_service import ConversationService
from app.services.insurance_service import InsuranceService
from app.services.notification_service import NotificationService

log = get_logger(__name__)


def _describe_action(action: dict) -> str:
    """Stored in place of a button press. Contact details in actions are never stored verbatim."""
    labels = {"submit_intake": "[submitted contact details]", "verify_otp": "[entered verification code]",
              "insurance_check": "[submitted insurance details]"}
    return labels.get(action["type"], f"[{action['type'].replace('_', ' ')}]")


def agentic_summary(agents: dict, llm: LLMManager | None, settings=None) -> dict[str, Any]:
    """Which agents run in agentic mode, logged once at startup with warnings for settings that do nothing."""
    s = settings or get_settings()
    mode = s.agent_mode.strip().lower()
    names = [n.strip().lower() for n in s.agentic_agents.split(",") if n.strip()]
    capable = sorted(["supervisor", *(n for n, a in agents.items() if a.supports_agentic)])
    unknown = [n for n in names if n not in capable and n not in ("all", "*")]
    tools_ok = llm is not None and llm.supports_tools
    active = [n for n in capable if agentic_enabled(n, s)] if mode == "agentic" else []
    if mode not in ("deterministic", "agentic"):
        log.warning("AGENT_MODE=%r is not valid (deterministic | agentic); running deterministic", s.agent_mode)
    if unknown:
        log.warning("AGENTIC_AGENTS lists %s, which cannot run agentic; agentic-capable: %s",
                    ", ".join(unknown), ", ".join(capable))
    if active and not tools_ok:
        log.warning("AGENT_MODE=agentic but the LLM (%s) cannot call tools; every agent runs deterministic",
                    llm.identity if llm else "none")
        active = [n for n in active if n == "supervisor" and llm is not None and not llm.is_mock]
    log.info("Agent mode: %s; agentic: %s", mode, ", ".join(active) or "none")
    return {"mode": mode, "active": active, "capable": capable, "unknown": unknown, "llm_tools": tools_ok}


class Orchestrator:
    def __init__(self, mcp: MCPClient, llm: LLMManager | None):
        self.mcp = mcp
        self.llm = llm
        self.agents = {
            "patient_intake": PatientIntakeAgent(llm), "hospital_rag": HospitalRagAgent(llm),
            "appointment": AppointmentAgent(llm), "insurance": InsuranceAgent(llm),
            "followup": FollowupAgent(llm), "escalation": EscalationAgent(llm),
        }
        self.graph = build_graph(self.agents, llm)
        self.agentic = agentic_summary(self.agents, llm)

    # ---------------------------------------------------------------- chat

    async def _run(self, state: dict, gateway: ToolGateway) -> dict:
        return await self.graph.ainvoke(state, config={"configurable": {"gateway": gateway}, "recursion_limit": 30})

    def _payload(self, result: dict, gateway: ToolGateway) -> dict[str, Any]:
        trace = [a for a in result.get("agent_trace", []) if a not in ("supervisor",)]
        return {
            "conversation_id": result["conversation_id"],
            "reply": result.get("response", ""),
            "agent": trace[-1] if trace else "supervisor",
            "agent_trace": result.get("agent_trace", []),
            "intent": result.get("intent") or "unknown",
            "intent_source": result.get("intent_source", ""),
            "status": result.get("status", "completed"),
            "sources": result.get("sources", []),
            "ui": result.get("ui", {}),
            "verification": gateway.verification(),
            "approval": result.get("approval"),
            "handoff": result.get("handoff"),
            "emergency": bool(result.get("flags", {}).get("emergency")),
            "tool_calls": gateway.calls,
            "agent_steps": result.get("agent_steps", []),
        }

    async def handle(self, session_id: str, message: str, action: dict | None = None,
                     conversation_id: str | None = None) -> dict[str, Any]:
        with session_scope() as db:
            convs = ConversationService(db)
            conv = convs.get_or_create(session_id, conversation_id)
            persisted = convs.load_state(conv)
            history = convs.recent(conv.id, get_settings().agent_history_messages)  # before this turn's message
            convs.add_message(conv.id, "user", message if not action else _describe_action(action))
            conv_id = conv.id
        state = initial_state(conv_id, session_id, message, action, persisted, history)
        gateway = ToolGateway(self.mcp, session_id, conv_id)
        result = await self._run(state, gateway)
        payload = self._payload(result, gateway)
        with session_scope() as db:
            convs = ConversationService(db)
            convs.save_state(conv_id, persisted_view(result))
            convs.add_message(conv_id, "assistant", payload["reply"], agent=payload["agent"],
                              metadata={"intent": payload["intent"], "status": payload["status"],
                                        "trace": payload["agent_trace"], "sources": payload["sources"],
                                        "emergency": payload["emergency"]})
        return payload

    # ----------------------------------------------------- human in the loop
    async def submit_review(self, staff_id: int, staff_role: str, approval_id: int, decision: str, reason: str,
                            modified_payload: dict | None = None) -> dict[str, Any]:
        """Record a staff decision via the escalation MCP server, then resume the paused workflow."""
        principal = Principal(agent="staff_console", role="staff", staff_id=staff_id, staff_role=staff_role,
                              session_id=f"staff-{staff_id}")
        res = await self.mcp.call_tool("submit_human_review", {
            "approval_id": approval_id, "decision": decision, "reason": reason,
            "modified_payload": modified_payload}, principal)
        approval = res.unwrap()["approval"]
        resume = None
        if approval["status"] != "escalated":
            resume = await self.resume_approval(approval_id)
        return {"approval": approval, "resume": resume}

    async def assign_ticket(self, staff_id: int, staff_role: str, ticket_id: int, assignee_id: int | None) -> dict:
        principal = Principal(agent="staff_console", role="staff", staff_id=staff_id, staff_role=staff_role,
                              session_id=f"staff-{staff_id}")
        res = await self.mcp.call_tool("assign_human_agent", {"ticket_id": ticket_id, "assignee_staff_id": assignee_id},
                                       principal)
        return res.unwrap()["ticket"]

    async def resume_approval(self, approval_id: int) -> dict[str, Any]:
        """Continue the workflow that was paused for ``approval_id`` according to the staff decision."""
        with session_scope() as db:
            svc = ApprovalService(db)
            ap = svc.get(approval_id)
            if ap.status in ("pending", "escalated"):
                raise Conflict("The request has not been decided yet", code="NOT_DECIDED")
            if ap.resumed_at is not None:
                return {"resumed": False, "reason": "already_resumed"}
            if ap.type == "insurance_exception":
                InsuranceService(db).apply_staff_decision(ap)
            info = {"id": ap.id, "reference": ap.reference, "type": ap.type, "status": ap.status,
                    "reason": ap.decision_reason or "", "payload": svc.effective_payload(ap),
                    "session_id": ap.session_id or "", "conversation_id": ap.conversation_id,
                    "patient_id": ap.patient_id}
            persisted, conv_id = {}, info["conversation_id"]
            if conv_id:
                conv = ConversationService(db).get(conv_id)
                if conv is None or conv.session_id != info["session_id"]:
                    conv_id = None  # never write into a conversation the approval does not belong to
                else:
                    persisted = ConversationService(db).load_state(conv)
        action = {"type": "approval_resolved", "approval_id": info["id"], "reference": info["reference"],
                  "approval_type": info["type"], "decision": info["status"], "reason": info["reason"],
                  "payload": info["payload"]}
        state = initial_state(conv_id or "", info["session_id"], "", action, persisted)
        gateway = ToolGateway(self.mcp, info["session_id"], conv_id or "", SystemGrant(info["id"], info["patient_id"]))
        result = await self._run(state, gateway)
        resume_result = result.get("resume_result") or {}
        with session_scope() as db:
            ApprovalService(db).record_resume_result(info["id"], {**resume_result, "message": result.get("response", "")})
            if conv_id:
                convs = ConversationService(db)
                convs.save_state(conv_id, persisted_view(result))
                convs.add_message(conv_id, "assistant", result.get("response", ""), agent=result["agent_trace"][-1],
                                  metadata={"approval": info["reference"], "decision": info["status"]})
            ap_out = approval_out(ApprovalService(db).get(info["id"]))
        audit("workflow_resumed", actor_type="system", actor_id="orchestrator", resource_type="approval",
              resource_id=info["id"], details={"decision": info["status"], "executed": resume_result.get("executed")})
        return {"resumed": True, "result": resume_result, "message": result.get("response", ""),
                "approval": ap_out, "tool_calls": gateway.calls}

    async def run_due_reminders(self, within_hours: int = 24) -> dict[str, Any]:
        """Send reminders for confirmed appointments starting within ``within_hours`` (follow-up job)."""
        with session_scope() as db:
            due = NotificationService(db).due_reminders(within_hours)
        sent, failed = 0, 0
        for appointment_id, patient_id in due:
            principal = Principal(agent="followup", role="system", patient_id=patient_id, session_id="reminder-job")
            res = await self.mcp.call_tool("send_appointment_reminder", {"appointment_id": appointment_id}, principal)
            if res.ok:
                sent += 1
            else:
                failed += 1
        return {"due": len(due), "sent": sent, "failed": failed}

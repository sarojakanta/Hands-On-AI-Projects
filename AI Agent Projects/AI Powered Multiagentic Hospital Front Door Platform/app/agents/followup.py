"""Follow-up Agent: appointment reminders and patient notifications (mock SMS/e-mail).

Patients can ask for a reminder in chat. Scheduled reminders for every appointment due in
the next 24 hours run through :meth:`Orchestrator.run_due_reminders`, which calls this agent's
tools with a system principal per patient.
"""
from app.agents.base import ON_ITS_WAY, Agent, failure_text, reply, when
from app.agents.runtime import AgentRuntime, AgentSpec
from app.core.clock import now
from app.core.logging import get_logger
from app.orchestrator.state import ConversationState
from app.orchestrator.tools import AgentTools

log = get_logger(__name__)

# Agentic mode: the model works out WHICH appointment the patient means ("my skin doctor visit"). Sending is
# never done by the model: code checks the id is one of the patient's own confirmed appointments, then sends.
FOLLOWUP_SPEC = AgentSpec(
    name="followup",
    system_prompt=(
        "You help patients of Greenfield City Hospital get a reminder for an upcoming appointment. Call "
        "get_patient_appointments, pick the confirmed appointment the patient means (by doctor, department, day "
        "or reference; if they don't say, the next one), then call send_appointment_reminder with its "
        "appointment_id. If several match and it is unclear, ask one short question."
    ),
    include={"get_patient_appointments", "send_appointment_reminder"},
    confirm_tools={"send_appointment_reminder": "send the reminder"},
    max_tokens=250,
)


class FollowupAgent(Agent):
    name = "followup"
    supports_agentic = True

    async def run_agentic(self, state: ConversationState, tools: AgentTools) -> dict | None:
        msg = state.get("message", "") or ""
        if state.get("action") or not msg.strip() or not tools.verification().get("verified"):
            return None  # buttons and verification stay deterministic
        wf = dict(state.get("workflow") or {})
        context = f"Current date and time: {now().strftime('%A %d %B %Y, %H:%M')}."
        res = await AgentRuntime(self.llm).run(FOLLOWUP_SPEC, tools, msg, context=context)
        if not res.ok or res.pending is None:
            if res.ok and res.text.strip().endswith("?"):  # "Which one: the cardiology or the skin visit?"
                return {**reply(res.text.strip(), status="awaiting_input"), "agent_steps": res.steps}
            log.info("Follow-up agent (agentic) stopped with %s and no reminder; using the deterministic flow", res.stop)
            return None
        own = await tools.call("get_patient_appointments", upcoming_only=True)
        if not own.ok:
            return None
        try:
            wanted = int(res.pending.arguments.get("appointment_id"))
        except (TypeError, ValueError):
            wanted = None
        target = next((a for a in own.data["appointments"] if a["status"] == "confirmed" and a["id"] == wanted), None)
        if target is None:  # not one of the patient's confirmed appointments
            log.info("Follow-up agent (agentic) proposed an appointment that is not the patient's; deterministic flow")
            return None
        update = await self._send(tools, wf, target)
        update["agent_steps"] = res.steps
        return update

    async def run(self, state: ConversationState, tools: AgentTools) -> dict:
        wf = dict(state.get("workflow") or {})
        if not tools.verification().get("verified"):
            new_wf = {**wf, "resume_agent": self.name, "resume_stage": "awaiting_verification_for_followup",
                      "stage": "intake_requested"}
            return reply("I can send you appointment reminders. First I need to verify your mobile number.",
                         status="awaiting_verification", workflow=new_wf, next_agent="patient_intake")
        res = await tools.call("get_patient_appointments", upcoming_only=True)
        if not res.ok:
            return reply(failure_text(res), status="error")
        appts = [a for a in res.data["appointments"] if a["status"] == "confirmed"]
        action = state.get("action") or {}
        if action.get("type") == "send_reminder" and action.get("appointment_id"):
            appts = [a for a in appts if a["id"] == action["appointment_id"]]
        if not appts:
            return reply("You don't have any upcoming confirmed appointments to remind you about.",
                         workflow={k: v for k, v in wf.items() if k != "stage"})
        return await self._send(tools, wf, appts[0])

    async def _send(self, tools: AgentTools, wf: dict, target: dict) -> dict:
        sent = await tools.call("send_appointment_reminder", appointment_id=target["id"])
        if not sent.ok:
            return reply(failure_text(sent), status="error")
        statuses = sent.data["notifications"]
        delivered = [n["recipient"] for n in statuses if n["status"] == "sent"]
        on_way = [n["recipient"] for n in statuses if n["status"] in ON_ITS_WAY]
        failed = [n["recipient"] for n in statuses if n["status"] != "sent" and n["status"] not in ON_ITS_WAY]
        text = f"Reminder for **{target['reference']}** ({target['doctor_name']}, {when(target['start_time'])})"
        text += (f" sent to {', '.join(delivered)}." if delivered
                 else f" is on its way to {', '.join(on_way)}." if on_way else " could not be delivered.")
        if failed:
            text += f" Delivery failed for {', '.join(failed)}."
        text += " We also send automatic reminders 24 hours and 2 hours before each appointment."
        return reply(text, workflow={k: v for k, v in wf.items() if k != "stage"},
                     ui={"notifications": statuses})

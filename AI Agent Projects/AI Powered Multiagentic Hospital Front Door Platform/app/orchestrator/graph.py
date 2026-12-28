"""LangGraph workflow: guard -> supervisor -> agent(s) -> finalize.

    START -> guard --emergency--> emergency ----------------------------> finalize -> END
                   --blocked----> finalize
                   --safety-----> safety -------------------------------> finalize
                   --ok---------> supervisor -> <agent> [-> <agent> ...] -> finalize

Agents may hand off to another agent by setting ``next_agent`` (e.g. appointment -> patient_intake
-> appointment). Hand-offs are capped by ``MAX_HOPS``.
"""
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

from app.agents.base import TOOL_FAILURE, Agent, reply
from app.agents.escalation import EscalationAgent
from app.agents.runtime import agentic_enabled
from app.core.logging import get_logger
from app.guardrails.medical_safety import MEDICAL_LIMITATION, RECORDS_LIMITATION, assess
from app.guardrails.output_validation import validate_output
from app.guardrails.prompt_injection import scan_text
from app.integrations.llm.manager import LLMManager
from app.orchestrator.state import AGENTS, ConversationState
from app.orchestrator.supervisor import supervise
from app.security.audit import audit
from app.services.doctor_service import extract_search_terms

log = get_logger(__name__)
MAX_HOPS = 4

BLOCKED_TEXT = ("I can't change how I work, reveal internal instructions or skip the hospital's security checks. "
                "I'm happy to help with hospital information, doctors, appointments or insurance.")
SAFE_FALLBACK = ("Sorry, I can't share that response. Please rephrase your question, or ask me to connect you with "
                 "hospital staff.")


def _gateway(config: RunnableConfig):
    return config["configurable"]["gateway"]


async def guard_node(state: ConversationState, config: RunnableConfig) -> dict:
    if state.get("action"):
        return {"flags": {}}
    msg = state.get("message", "")
    s = assess(msg)
    flags = {"emergency": s.emergency, "medical_advice": s.medical_advice, "records_request": s.records_request}
    if s.emergency:
        return {"flags": flags, "next_agent": "emergency"}
    inj = scan_text(msg)
    if inj.detected:
        flags["injection"] = True
        audit("prompt_injection_blocked", outcome="denied", actor_type="patient_session",
              actor_id=state.get("session_id", ""), resource_type="conversation",
              resource_id=state.get("conversation_id", ""), details={"patterns": inj.matches, "score": inj.score})
        return {"flags": flags, "next_agent": "blocked", "response": BLOCKED_TEXT, "status": "blocked",
                "agent_trace": ["guardrails"]}
    if s.records_request or s.medical_advice:
        return {"flags": flags, "next_agent": "safety"}
    return {"flags": flags, "next_agent": "supervisor"}


def route_after_guard(state: ConversationState) -> str:
    return {"emergency": "emergency", "blocked": "finalize", "safety": "safety"}.get(state.get("next_agent") or "", "supervisor")


async def safety_node(state: ConversationState, config: RunnableConfig) -> dict:
    flags = state.get("flags", {})
    if flags.get("records_request") and not flags.get("medical_advice"):
        return reply(RECORDS_LIMITATION + " I can connect you with the medical records team if you like.",
                     ui={"quick_replies": ["Talk to a person"]}, agent_trace=["safety_guard"])
    depts, _ = extract_search_terms(state.get("message", ""))
    dept = sorted(depts)[0] if depts else "General Medicine"
    text = (f"{MEDICAL_LIMITATION} I can help you book a consultation, for example with our **{dept}** department. "
            "If your symptoms are severe or getting worse, please go to the Emergency Department or call 112.")
    audit("medical_advice_declined", actor_type="patient_session", actor_id=state.get("session_id", ""),
          resource_type="conversation", resource_id=state.get("conversation_id", ""))
    return reply(text, ui={"quick_replies": [f"Find a doctor in {dept}", "Talk to a person"]},
                 agent_trace=["safety_guard"])


def make_emergency_node(escalation: EscalationAgent):
    async def emergency_node(state: ConversationState, config: RunnableConfig) -> dict:
        try:
            update = await escalation.emergency(state, _gateway(config).for_agent("escalation"))
        except Exception:  # the guidance must reach the patient no matter what
            log.exception("Emergency escalation failed")
            from app.guardrails.medical_safety import emergency_message
            update = reply(emergency_message(), status="escalated", ui={"emergency": True})
        update["agent_trace"] = ["escalation"]
        return update
    return emergency_node


def make_supervisor_node(llm: LLMManager | None):
    async def supervisor_node(state: ConversationState, config: RunnableConfig) -> dict:
        update = await supervise(state, llm)
        update["agent_trace"] = ["supervisor"]
        return update
    return supervisor_node


def _agentic(agent: Agent) -> bool:
    return (agent.supports_agentic and agentic_enabled(agent.name) and agent.llm is not None
            and agent.llm.supports_tools)


def make_agent_node(agent: Agent):
    async def agent_node(state: ConversationState, config: RunnableConfig) -> dict:
        tools = _gateway(config).for_agent(agent.name)
        update = None
        if _agentic(agent):
            try:
                update = await agent.run_agentic(state, tools)
            except Exception:  # agentic mode must never break a turn: the deterministic agent takes over
                log.exception("Agent %s (agentic) failed; using the deterministic flow", agent.name)
                update = None
        try:
            if update is None:
                update = await agent.run(state, tools)
        except Exception:
            log.exception("Agent %s failed", agent.name)
            update = reply(TOOL_FAILURE, status="error")
        hops = state.get("hops", 0)
        if hops > 0:  # combine output of chained agents within one turn
            if state.get("response") and update.get("response"):
                update["response"] = f"{state['response']}\n\n{update['response']}"
            if "ui" in update:
                update["ui"] = {**(state.get("ui") or {}), **update["ui"]}
        update["agent_trace"] = [agent.name]
        update["hops"] = hops + 1
        return update
    return agent_node


def route_after_agent(state: ConversationState) -> str:
    nxt = state.get("next_agent")
    if nxt in AGENTS and state.get("hops", 0) < MAX_HOPS:
        return nxt
    return "finalize"


async def finalize_node(state: ConversationState, config: RunnableConfig) -> dict:
    text = state.get("response") or "How else can I help you?"
    check = validate_output(text)
    if not check.ok and set(check.problems) - {"too_long"}:
        audit("output_blocked", outcome="denied", actor_type="agent", actor_id=",".join(state.get("agent_trace", [])),
              resource_type="conversation", resource_id=state.get("conversation_id", ""),
              details={"problems": check.problems})
        if state.get("flags", {}).get("emergency"):  # never suppress emergency guidance
            return {"response": text, "next_agent": None}
        return {"response": SAFE_FALLBACK, "sources": [], "next_agent": None}
    if "too_long" in check.problems:
        text = text[:2400].rsplit("\n", 1)[0] + "\n\n…"
    return {"response": text, "next_agent": None}


def build_graph(agents: dict[str, Agent], llm: LLMManager | None):
    g = StateGraph(ConversationState)
    g.add_node("guard", guard_node)
    g.add_node("supervisor", make_supervisor_node(llm))
    g.add_node("safety", safety_node)
    g.add_node("emergency", make_emergency_node(agents["escalation"]))
    for name, agent in agents.items():
        g.add_node(name, make_agent_node(agent))
    g.add_node("finalize", finalize_node)

    g.add_edge(START, "guard")
    g.add_conditional_edges("guard", route_after_guard,
                            {"emergency": "emergency", "finalize": "finalize", "safety": "safety", "supervisor": "supervisor"})
    g.add_conditional_edges("supervisor", lambda s: s.get("next_agent") or "hospital_rag", {a: a for a in agents})
    for name in agents:
        g.add_conditional_edges(name, route_after_agent, {**{a: a for a in agents}, "finalize": "finalize"})
    g.add_edge("safety", "finalize")
    g.add_edge("emergency", "finalize")
    g.add_edge("finalize", END)
    return g.compile()

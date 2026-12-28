"""LangGraph conversation state.

``workflow``, ``verification``, ``approval``, ``handoff`` and ``intent`` persist across turns
(stored in ``conversations.state_json``); everything else is per-turn.
"""
import operator
from typing import Annotated, Any, TypedDict

PERSISTED_KEYS = ("workflow", "verification", "approval", "handoff", "intent")

AGENTS = ("patient_intake", "hospital_rag", "appointment", "insurance", "followup", "escalation")


class ConversationState(TypedDict, total=False):
    # identity / turn input
    conversation_id: str
    session_id: str
    message: str
    action: dict[str, Any] | None
    # shared memory: recent stored messages of this conversation, oldest first (masked; per turn, not persisted)
    history: list[dict]
    # routing
    intent: str
    intent_confidence: float
    intent_source: str  # action | workflow | rules | llm | default
    next_agent: str | None
    hops: int
    agent_trace: Annotated[list[str], operator.add]
    # execution
    status: str  # completed | awaiting_input | awaiting_verification | awaiting_confirmation | awaiting_approval | escalated | blocked | error
    response: str
    sources: list[dict]
    ui: dict[str, Any]
    tool_calls: Annotated[list[dict], operator.add]
    # agentic mode: one entry per LLM step / tool call (no prompts or reasoning text are kept)
    agent_steps: Annotated[list[dict], operator.add]
    flags: dict[str, bool]
    rag: dict[str, Any]
    resume_result: dict[str, Any]
    # persisted workflow state
    workflow: dict[str, Any]
    verification: dict[str, Any]
    approval: dict[str, Any] | None
    handoff: dict[str, Any] | None


def initial_state(conversation_id: str, session_id: str, message: str, action: dict | None,
                  persisted: dict | None = None, history: list[dict] | None = None) -> ConversationState:
    persisted = persisted or {}
    return ConversationState(
        conversation_id=conversation_id, session_id=session_id, message=message, action=action,
        history=list(history or []),
        intent=persisted.get("intent", ""), intent_confidence=0.0, intent_source="", next_agent=None, hops=0,
        agent_trace=[], status="completed", response="", sources=[], ui={}, tool_calls=[], agent_steps=[], flags={},
        rag={},
        workflow=persisted.get("workflow") or {}, verification=persisted.get("verification") or {"verified": False},
        approval=persisted.get("approval"), handoff=persisted.get("handoff"),
    )


def persisted_view(state: ConversationState) -> dict:
    return {k: state.get(k) for k in PERSISTED_KEYS}

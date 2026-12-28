"""Agentic phase 3: LLM supervisor routing with shared conversation memory (fake LLM, no network)."""
import asyncio

import pytest

from app.core.config import get_settings
from app.orchestrator.supervisor import supervise
from app.services.conversation_service import ConversationService

HISTORY = [{"role": "user", "content": "I need a heart specialist", "agent": None},
           {"role": "assistant", "content": "Here are the matching doctors: Dr. Anika Rao ...", "agent": "appointment"}]


class FakeLLM:
    """Only what the supervisor uses: is_mock and complete_json."""

    is_mock = False

    def __init__(self, answer):
        self.answer = answer
        self.seen = []

    async def complete_json(self, messages, max_tokens=600):
        self.seen.append(messages)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def agentic_supervisor(monkeypatch):
    monkeypatch.setattr(get_settings(), "agent_mode", "agentic")
    monkeypatch.setattr(get_settings(), "agentic_agents", "appointment,supervisor")


def route(llm, message, workflow=None, history=None, action=None, intent=""):
    state = {"message": message, "workflow": workflow or {}, "history": history or [], "action": action,
             "intent": intent}
    return asyncio.run(supervise(state, llm))


def test_follow_up_is_routed_from_the_conversation(agentic_supervisor):
    llm = FakeLLM({"intent": "doctor_search", "confidence": 0.9})
    out = route(llm, "what about tomorrow?", history=HISTORY)
    assert out["next_agent"] == "appointment" and out["intent"] == "doctor_search"
    assert out["intent_source"] == "llm_supervisor" and out["agent_steps"][0]["agent"] == "supervisor"
    system, user = llm.seen[0]
    assert "manage_appointment" in system.content and "untrusted" in system.content
    assert "Patient: I need a heart specialist" in user.content and "Assistant (appointment)" in user.content
    assert "what about tomorrow?" in user.content


def test_model_decides_where_rules_would_guess(agentic_supervisor):
    # the rules read "Can I change ..." as a policy question; the model sees the patient wants to act
    llm = FakeLLM({"intent": "manage_appointment", "confidence": 0.85})
    out = route(llm, "Can I change my appointment to Friday please")
    assert out["next_agent"] == "appointment" and out["intent"] == "manage_appointment"


def test_workflow_step_is_part_of_the_context(agentic_supervisor):
    llm = FakeLLM({"intent": "hospital_info", "confidence": 0.8})
    out = route(llm, "and how much is the fee?", workflow={"stage": "selecting_doctor"}, intent="doctor_search")
    assert out["next_agent"] == "hospital_rag"
    assert "Current workflow step: selecting_doctor" in llm.seen[0][1].content


def test_explicit_requests_and_deterministic_steps_skip_the_model(agentic_supervisor):
    llm = FakeLLM({"intent": "hospital_info", "confidence": 1})
    assert route(llm, "I want to talk to a person")["next_agent"] == "escalation"
    assert route(llm, "This is a complaint about the billing desk")["next_agent"] == "escalation"
    assert route(llm, "", action={"type": "select_doctor", "doctor_id": 3})["next_agent"] == "appointment"
    assert route(llm, "Ravi Kumar 9876543210", workflow={"stage": "awaiting_intake"})["next_agent"] == "patient_intake"
    assert route(llm, "2", workflow={"stage": "selecting_slot", "slot_options": [1, 2]})["next_agent"] == "appointment"
    assert llm.seen == []


@pytest.mark.parametrize("answer", [None, {"intent": "pharmacy_bot", "confidence": 0.99},
                                    {"intent": "insurance", "confidence": 0.2}, RuntimeError("model down")])
def test_rules_decide_when_the_model_fails_or_is_unsure(agentic_supervisor, answer):
    llm = FakeLLM(answer)
    out = route(llm, "What are the visiting hours?")
    assert out["next_agent"] == "hospital_rag" and out["intent_source"] == "rules" and len(llm.seen) == 1


def test_supervisor_is_off_unless_enabled():
    llm = FakeLLM({"intent": "insurance", "confidence": 1})
    out = route(llm, "What are the visiting hours?")
    assert out["intent_source"] == "rules" and llm.seen == []


def test_recent_messages_are_the_shared_memory(db):
    from app.services.session_service import SessionService

    session, _ = SessionService(db).create()
    convs = ConversationService(db)
    conv = convs.get_or_create(session.id, None)
    convs.add_message(conv.id, "user", "My number is 9876543210, I need a cardiologist")
    convs.add_message(conv.id, "assistant", "Here are the matching doctors", agent="appointment")
    convs.add_message(conv.id, "system", "internal note")
    convs.add_message(conv.id, "user", "My code is 123456")
    recent = convs.recent(conv.id, limit=3)
    assert [m["role"] for m in recent] == ["user", "assistant", "user"]
    assert "9876543210" not in recent[0]["content"] and "123456" not in recent[2]["content"]  # masked at rest
    assert recent[1]["agent"] == "appointment" and convs.recent(conv.id, limit=0) == []


# ------------------------------------------------------------- startup summary (phase 6)
def test_startup_summary_reports_active_agents_and_typos(caplog):
    from app.agents.appointment import AppointmentAgent
    from app.agents.escalation import EscalationAgent
    from app.integrations.llm.providers import MockProvider
    from app.integrations.llm.manager import LLMManager
    from app.orchestrator.engine import agentic_summary

    agents = {"appointment": AppointmentAgent(None), "escalation": EscalationAgent(None)}
    tool_llm = LLMManager([MockProvider(tool_script=[])])
    s = get_settings().model_copy(update={"agent_mode": "agentic", "agentic_agents": "appointment, apointment, escalation"})
    out = agentic_summary(agents, tool_llm, s)
    assert out["active"] == ["appointment"] and out["unknown"] == ["apointment", "escalation"]
    assert "apointment" in caplog.text

    plain = LLMManager([MockProvider()])  # cannot call tools
    out = agentic_summary(agents, plain, s.model_copy(update={"agentic_agents": "all"}))
    assert out["active"] == [] and not out["llm_tools"] and "cannot call tools" in caplog.text
    assert agentic_summary(agents, tool_llm, get_settings())["active"] == []  # default: deterministic

"""Agent routing evaluation: labelled utterances -> expected agent (deterministic, mock LLM).

Reports accuracy and requires 100% on this set so regressions in routing rules are caught.
"""
import json

import pytest

from app.integrations.llm.manager import LLMManager
from app.integrations.llm.providers import MockProvider
from app.orchestrator.routing import classify
from app.orchestrator.state import initial_state
from app.orchestrator.supervisor import supervise

DATASET = [
    ("What departments are available?", "hospital_rag"),
    ("What are the visiting hours for the ICU?", "hospital_rag"),
    ("Where is the hospital located?", "hospital_rag"),
    ("Is there parking?", "hospital_rag"),
    ("What is your cancellation policy?", "hospital_rag"),
    ("Can I cancel my appointment the same day?", "hospital_rag"),
    ("How do I register as a new patient?", "hospital_rag"),
    ("hello", "hospital_rag"),
    ("I want to consult a cardiologist.", "appointment"),
    ("Do you have a pediatrician?", "appointment"),
    ("Which doctor should I see for knee pain?", "appointment"),
    ("Book an appointment with Dr. Anika Rao", "appointment"),
    ("I need to see a skin specialist", "appointment"),
    ("Cancel my appointment", "appointment"),
    ("I want to reschedule my booking", "appointment"),
    ("Show my appointments", "appointment"),
    ("Is BlueLeaf insurance accepted?", "insurance"),
    ("Check my insurance eligibility", "insurance"),
    ("Do you support cashless treatment?", "insurance"),
    ("Remind me about my appointment", "followup"),
    ("I want to talk to a human", "escalation"),
    ("I want to file a complaint about the billing staff", "escalation"),
    ("What is the status of SUP-ABC234?", "escalation"),
    # visitor FAQ set (December 2026)
    ("Do you have an orthopaedic department?", "hospital_rag"),
    ("Do you provide dental services?", "hospital_rag"),
    ("Which doctors are available today?", "appointment"),
    ("What slots are available tomorrow?", "appointment"),
    ("Who is the senior cardiologist?", "appointment"),
    ("Can I book an appointment for my father?", "hospital_rag"),
    ("Can I book an appointment without registering?", "hospital_rag"),
    ("How do I confirm my appointment?", "hospital_rag"),
    ("How can I cancel my appointment?", "hospital_rag"),
    ("Can I change my selected doctor?", "hospital_rag"),
    ("What is my appointment date and time?", "appointment"),
    ("What is the consultation fee?", "hospital_rag"),
    ("Can I pay online?", "hospital_rag"),
    ("Do you accept cash?", "hospital_rag"),
    ("Do you provide X-ray, CT scan, and MRI services?", "hospital_rag"),
    ("Is Aadhaar mandatory for registration?", "hospital_rag"),
    ("How long is a slot held while I review my booking?", "hospital_rag"),
    ("Is emergency care available 24/7?", "hospital_rag"),
    ("When is my next follow-up?", "appointment"),
    ("I haven't received my appointment confirmation.", "appointment"),
    ("Can I speak to a hospital representative?", "escalation"),
    ("How can I request a callback?", "escalation"),
    # action requests must stay actions
    ("Can you cancel my appointment?", "appointment"),
    ("Can I cancel APT-ABC234?", "appointment"),
    ("Can I book an appointment with a cardiologist?", "appointment"),
]


async def _route(message: str, llm=None) -> str:
    state = initial_state("c", "s", message, None, {})
    return (await supervise(state, llm))["next_agent"]


async def test_routing_accuracy_report():
    results = [(m, exp, await _route(m)) for m, exp in DATASET]
    wrong = [(m, exp, got) for m, exp, got in results if exp != got]
    accuracy = 1 - len(wrong) / len(results)
    print(json.dumps({"routing_accuracy": round(accuracy, 3), "n": len(results), "errors": wrong}, indent=2))
    assert not wrong, wrong


async def test_llm_fallback_used_only_for_unknown_and_is_constrained():
    scripted = MockProvider(scripted=['{"intent": "insurance", "confidence": 0.8}'])
    scripted.name = "scripted"  # behaves as a real provider in the manager
    llm = LLMManager([scripted])
    llm_is_mock = type(llm).is_mock
    try:
        type(llm).is_mock = property(lambda self: False)
        assert classify("Who pays for my bill?")[0] == "unknown"
        assert await _route("Who pays for my bill?", llm) == "insurance"
        assert len(scripted.calls) == 1
        user_prompt = scripted.calls[0][1].content
        assert user_prompt.startswith("<untrusted_data")  # visitor text passed as data
        # LLM output outside the allowed intents is ignored
        bad = MockProvider(scripted=['{"intent": "delete_all_records", "confidence": 0.99}'])
        assert await _route("Who pays for my bill?", LLMManager([bad])) == "hospital_rag"
        # rule-matched intents never reach the LLM
        counting = MockProvider(scripted=['{"intent": "insurance", "confidence": 0.9}'])
        assert await _route("I want to consult a cardiologist", LLMManager([counting])) == "appointment"
        assert counting.calls == []
    finally:
        type(llm).is_mock = llm_is_mock


@pytest.mark.parametrize("stage,message,expected", [
    ("awaiting_otp", "123456", "patient_intake"),
    ("awaiting_intake", "Ravi Kumar 9000000001", "patient_intake"),
    ("awaiting_booking_confirmation", "yes", "appointment"),
    ("selecting_doctor", "2", "appointment"),
    ("offered_handoff", "yes", "escalation"),
    ("awaiting_insurance_details", "BLF123456789", "insurance"),
    ("selecting_doctor", "What are the visiting hours?", "hospital_rag"),  # topic switch honoured
    ("awaiting_otp", "I want to speak to a person", "escalation"),
])
async def test_workflow_aware_routing(stage, message, expected):
    state = initial_state("c", "s", message, None, {"workflow": {"stage": stage}})
    assert (await supervise(state, None))["next_agent"] == expected

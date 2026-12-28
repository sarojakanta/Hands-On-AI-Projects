"""Agentic Appointment agent (phase 2) with the scripted mock LLM and fake MCP tools.

The model chooses the read tools and proposes an action; holds, cancellations and reschedules must go
through the deterministic summary / confirmation steps and never run directly.
"""
import asyncio

from app.agents.appointment import AGENT_RESUME_STAGE, AppointmentAgent
from app.integrations.llm.manager import LLMManager
from app.integrations.llm.providers import MockProvider
from app.mcp.client import ToolInfo, ToolResult

DOCTOR = {"id": 3, "full_name": "Dr. Manoj Pillai", "specialization": "Cardiologist", "department": "Cardiology",
          "qualifications": "MD, DM", "years_experience": 12, "languages": "English, Hindi",
          "consultation_fee": 800, "next_available": "2026-12-28T10:00:00"}
OTHER_DOCTOR_SLOT = {"id": 77, "doctor_id": 9, "start_time": "2026-12-29T11:00:00", "end_time": "2026-12-29T11:15:00"}
SLOTS = [{"id": 41, "doctor_id": 3, "start_time": "2026-12-28T10:00:00", "end_time": "2026-12-28T10:15:00"},
         {"id": 42, "doctor_id": 3, "start_time": "2026-12-28T10:30:00", "end_time": "2026-12-28T10:45:00"}]


def appointment(**kw) -> dict:
    a = {"id": 7, "reference": "APT-ABC123", "status": "confirmed", "doctor_id": 3, "doctor_name": "Dr. Manoj Pillai",
         "department": "Cardiology", "specialization": "Cardiologist", "room": "201", "slot_id": 40,
         "start_time": "2026-12-27T09:00:00", "end_time": "2026-12-27T09:15:00", "free_change_allowed": True}
    return {**a, **kw}


def _schema(**props) -> dict:
    return {"type": "object", "properties": {"auth_token": {"type": "string"}, **props}, "required": ["auth_token"]}


INT, STR = {"type": "integer"}, {"type": "string"}
CATALOG = {n: ToolInfo(n, "appointment", f"{n}.", s) for n, s in {
    "search_doctors": _schema(query=STR, limit=INT),
    "get_doctor_details": _schema(doctor_id=INT),
    "get_available_slots": _schema(doctor_id=INT, date_from=STR, date_to=STR, limit=INT),
    "get_department_information": _schema(department_name=STR),
    "get_patient_appointments": _schema(upcoming_only={"type": "boolean"}),
    "create_appointment_request": _schema(slot_id=INT, visit_type=STR),
    "confirm_appointment": _schema(appointment_id=INT),
    "cancel_appointment": _schema(appointment_id=INT, reason=STR),
    "reschedule_appointment": _schema(appointment_id=INT, new_slot_id=INT),
    "send_patient_notification": _schema(subject=STR, message=STR),
}.items()}


class FakeTools:
    def __init__(self, verified=True, appts=None):
        self.catalog = CATALOG
        self.conversation_id = "conv-1"
        self.verified = verified
        self.appts = appts if appts is not None else [appointment()]
        self.calls: list[tuple[str, dict]] = []

    def verification(self):
        return {"verified": self.verified}

    async def call(self, tool, **args):
        self.calls.append((tool, {k: v for k, v in args.items() if v is not None}))
        data = {"search_doctors": {"doctors": [DOCTOR]}, "get_doctor_details": {"doctor": DOCTOR},
                "get_available_slots": {"slots": SLOTS}, "get_patient_appointments": {"appointments": self.appts},
                "create_appointment_request": {"appointment": appointment(id=8, status="held", slot_id=args.get("slot_id"),
                                                                          start_time="2026-12-28T10:00:00")}}
        return ToolResult(True, data=data.get(tool, {}))

    def names(self):
        return [c[0] for c in self.calls]


def agent(script) -> AppointmentAgent:
    return AppointmentAgent(LLMManager([MockProvider(tool_script=script)]))


def run(a, tools, message, workflow=None, action=None):
    return asyncio.run(a.run_agentic({"message": message, "workflow": workflow or {}, "action": action}, tools))


def memory_with(**parts) -> dict:
    return {"agent_memory": {"doctors": {}, "slots": {}, "appointments": {}, "turns": [], **parts}}


SLOT_MEMORY = {"41": {"doctor_id": 3, "start": "2026-12-28T10:00:00"}, "77": {"doctor_id": 9, "start": "2026-12-29T11:00:00"}}
DOCTOR_MEMORY = {"3": {"name": "Dr. Manoj Pillai", "specialization": "Cardiologist", "department": "Cardiology", "fee": 800}}
APPT_MEMORY = {"7": {"reference": "APT-ABC123", "doctor_id": 3, "doctor": "Dr. Manoj Pillai",
                     "start": "2026-12-27T09:00:00", "status": "confirmed"}}


# ------------------------------------------------------------ answers
def test_model_searches_and_cards_come_from_the_tool_result():
    a = agent([[("search_doctors", {"query": "cardiology"})], "Dr. Manoj Pillai is our cardiologist."])
    tools = FakeTools()
    out = run(a, tools, "I need a heart specialist")
    assert out["response"] == "Dr. Manoj Pillai is our cardiologist."
    assert out["ui"] == {"doctors": [DOCTOR]} and out["workflow"]["stage"] == "selecting_doctor"
    assert out["workflow"]["doctor_options"] == [3] and out["workflow"]["doctor_fee"] == {"3": 800}
    mem = out["workflow"]["agent_memory"]
    assert mem["doctors"]["3"]["name"] == "Dr. Manoj Pillai"
    assert "turns" not in mem  # the conversation itself is the shared memory now
    assert [s.get("tool") for s in out["agent_steps"]] == ["search_doctors", None]
    assert tools.calls == [("search_doctors", {"query": "cardiology"})]


def test_slots_answer_gives_bookable_slot_cards():
    a = agent([[("get_available_slots", {"doctor_id": 3, "date_from": "2026-12-28T00:00"})], "Two times on Monday."])
    tools = FakeTools()
    out = run(a, tools, "When can I see Dr. Pillai on Monday?", memory_with(doctors=DOCTOR_MEMORY))
    assert out["ui"]["slots"] == SLOTS and out["ui"]["doctor"] == DOCTOR and out["ui"]["slot_mode"] == "book"
    assert out["workflow"]["stage"] == "selecting_slot" and out["workflow"]["slot_options"] == [41, 42]
    assert "get_doctor_details" in tools.names()  # the doctor card is loaded from the database, not the model


def test_cards_come_from_the_last_lookup_that_found_something():
    # Claude live: checked two doctors; the second had no times, the first's times must still be bookable cards
    class OneDoctorFree(FakeTools):
        async def call(self, tool, **args):
            if tool == "get_available_slots" and args.get("doctor_id") == 9:
                self.calls.append((tool, args))
                return ToolResult(True, data={"slots": []})
            return await super().call(tool, **args)

    a = agent([[("get_available_slots", {"doctor_id": 3}), ("get_available_slots", {"doctor_id": 9})],
               "Dr. Manoj Pillai has times tomorrow; the other doctor doesn't."])
    doctors = {**DOCTOR_MEMORY, "9": {"name": "Dr. Other", "specialization": "", "department": "", "fee": 500}}
    out = run(a, OneDoctorFree(), "Is one of them available tomorrow?", memory_with(doctors=doctors))
    assert out["ui"]["slots"] == SLOTS and out["workflow"]["stage"] == "selecting_slot"


def test_known_facts_and_date_reach_the_model():
    a = agent(["Which time suits you?"])
    run(a, FakeTools(), "the morning one please", memory_with(slots=SLOT_MEMORY, doctors=DOCTOR_MEMORY))
    system = a.llm.providers[0].tool_calls_seen[0][0].content
    assert "Current date and time" in system and "slot_id 41" in system and "doctor_id 3: Dr. Manoj Pillai" in system
    assert "verified" in system


def test_shared_conversation_memory_reaches_the_model():
    a = agent(["Dr. Manoj Pillai sees patients on Monday."])
    history = [{"role": "user", "content": "What does a cardiologist treat?", "agent": None},
               {"role": "assistant", "content": "Cardiologists treat heart conditions.", "agent": "hospital_rag"}]
    state = {"message": "Is there one free on Monday?", "workflow": {}, "action": None, "history": history}
    asyncio.run(a.run_agentic(state, FakeTools()))
    sent = a.llm.providers[0].tool_calls_seen[0]
    assert [(m.role, m.content) for m in sent[1:]] == [
        ("user", "What does a cardiologist treat?"), ("assistant", "Cardiologists treat heart conditions."),
        ("user", "Is there one free on Monday?")]


def test_guessed_doctor_id_is_refused_and_the_model_searches_instead():
    # what qwen3 did live: get_available_slots(doctor_id=1) without having seen doctor 1
    a = agent([[("get_available_slots", {"doctor_id": 1})], [("search_doctors", {"query": "cardiology"})],
               [("get_available_slots", {"doctor_id": 3})], "Dr. Manoj Pillai has two times on Monday."])
    tools = FakeTools()
    out = run(a, tools, "Is a cardiologist available on Monday?")
    assert tools.names() == ["search_doctors", "get_available_slots", "get_doctor_details"]  # the guess never ran
    assert out["agent_steps"][0]["code"] == "UNKNOWN_ID" and out["ui"]["slots"] == SLOTS
    refusal = a.llm.providers[0].tool_calls_seen[1][-1].content
    assert "UNKNOWN_ID" in refusal and "search_doctors" in refusal


def test_doctors_shown_by_the_database_flow_become_known_facts():
    # live run: turn 1 answered by the deterministic flow, turn 2 "Is one of them available tomorrow?"
    a = agent([[("get_available_slots", {"doctor_id": 3, "date_from": "2026-12-29T00:00"})], "Two times tomorrow."])
    tools = FakeTools()
    out = run(a, tools, "Is one of them available tomorrow?", {"stage": "selecting_doctor", "doctor_options": [3]})
    system = a.llm.providers[0].tool_calls_seen[0][0].content
    assert "doctor_id 3: Dr. Manoj Pillai" in system  # loaded from the database before the model runs
    assert tools.names()[:2] == ["get_doctor_details", "get_available_slots"]
    assert out["ui"]["slots"] == SLOTS and out["agent_steps"][0].get("code") is None  # the id was not refused


def test_answer_without_any_source_falls_back_to_the_database_flow():
    a = agent(["A cardiologist treats heart and blood vessel conditions."])
    assert run(a, FakeTools(), "What does a cardiologist treat?") is None
    # with facts from earlier turns, a short answer without a new lookup is fine
    b = agent(["Which of the two times suits you?"])
    out = run(b, FakeTools(), "hmm", memory_with(slots=SLOT_MEMORY, doctors=DOCTOR_MEMORY))
    assert out["response"] == "Which of the two times suits you?"


# ------------------------------------------------- proposals -> steps
def test_booking_proposal_shows_the_deterministic_summary_and_does_not_confirm():
    a = agent([[("create_appointment_request", {"slot_id": 41})]])
    tools = FakeTools()
    out = run(a, tools, "book the 10 am one", memory_with(slots=SLOT_MEMORY, doctors=DOCTOR_MEMORY))
    assert out["response"].startswith("Please review your booking") and "₹800" in out["response"]
    assert out["workflow"]["stage"] == "awaiting_booking_confirmation" and out["workflow"]["appointment_id"] == 8
    assert tools.names() == ["create_appointment_request"]  # a 10-minute hold only; never confirm_appointment
    assert out["ui"]["booking_summary"]["consultation_fee"] == 800


def test_invented_slot_id_is_not_booked():
    tools = FakeTools()
    assert run(agent([[("create_appointment_request", {"slot_id": 999})]]), tools, "book it", memory_with()) is None
    assert tools.calls == []


def test_late_cancellation_proposal_asks_for_confirmation_with_the_24h_rule():
    tools = FakeTools(appts=[appointment(free_change_allowed=False)])
    a = agent([[("get_patient_appointments", {})],
               [("cancel_appointment", {"appointment_id": 7, "reason": "invented by the model"})]])
    out = run(a, tools, "Cancel my appointment with Dr. Manoj Pillai")
    assert out["workflow"]["stage"] == "awaiting_cancel_confirmation" and out["workflow"]["late"] is True
    assert "must approve" in out["response"] and out["ui"]["cancel_summary"]["id"] == 7
    assert "cancel_appointment" not in tools.names()
    # the patient's "yes" is handled by the deterministic agent
    assert run(agent([]), tools, "yes", out["workflow"]) is None


def test_reschedule_proposal_goes_to_the_reschedule_confirmation():
    tools = FakeTools()
    a = agent([[("reschedule_appointment", {"appointment_id": 7, "new_slot_id": 41})]])
    out = run(a, tools, "move my appointment to Monday 10 am", memory_with(slots=SLOT_MEMORY, appointments=APPT_MEMORY))
    wf = out["workflow"]
    assert wf["stage"] == "awaiting_reschedule_confirmation" and wf["new_slot_id"] == 41 and wf["appointment_id"] == 7
    assert wf["late"] is False and "reschedule_appointment" not in tools.names()


def test_reschedule_to_another_doctors_slot_shows_this_doctors_times_instead():
    tools = FakeTools()
    a = agent([[("reschedule_appointment", {"appointment_id": 7, "new_slot_id": 77})]])
    out = run(a, tools, "move it", memory_with(slots=SLOT_MEMORY, appointments=APPT_MEMORY))
    assert out["workflow"]["stage"] == "selecting_reschedule_slot" and out["ui"]["slot_mode"] == "reschedule"
    assert "reschedule_appointment" not in tools.names()


def test_unknown_appointment_id_lists_the_patients_appointments():
    tools = FakeTools(appts=[appointment(), appointment(id=11, reference="APT-XYZ999")])
    out = run(agent([[("cancel_appointment", {"appointment_id": 55})]]), tools, "cancel it", memory_with())
    assert out["workflow"]["stage"] == "choosing_appointment" and "cancel_appointment" not in tools.names()


# ------------------------------------------------------- verification
def test_unverified_patient_is_handed_to_intake_and_the_request_resumes():
    tools = FakeTools(verified=False)
    out = run(agent([[("get_patient_appointments", {})]]), tools, "What are my appointments?")
    assert out["next_agent"] == "patient_intake" and out["status"] == "awaiting_verification"
    wf = out["workflow"]
    assert wf["resume_stage"] == AGENT_RESUME_STAGE and wf["agent_text"] == "What are my appointments?"
    assert tools.calls == []  # nothing was looked up before verification

    tools.verified = True  # Patient Intake verified the OTP and handed back in the same turn
    resumed = {**wf, "stage": AGENT_RESUME_STAGE}
    resumed.pop("resume_stage"), resumed.pop("resume_agent")
    a = agent([[("get_patient_appointments", {})], "You have one appointment on Sun 27 Dec."])
    out = run(a, tools, "123456", resumed)
    assert a.llm.providers[0].tool_calls_seen[0][-1].content == "What are my appointments?"  # not the OTP
    assert out["workflow"]["stage"] == "choosing_appointment" and "agent_text" not in out["workflow"]
    assert out["ui"]["appointments"][0]["reference"] == "APT-ABC123"


def test_unverified_request_for_own_appointments_goes_to_verification_without_the_model():
    a = agent(["I need your patient ID first."])  # what qwen3 answered live instead of calling the tool
    tools = FakeTools(verified=False)
    state = {"message": "Show my appointments", "workflow": {}, "action": None, "intent": "manage_appointment"}
    out = asyncio.run(a.run_agentic(state, tools))
    assert out["next_agent"] == "patient_intake" and out["workflow"]["agent_text"] == "Show my appointments"
    assert a.llm.providers[0].tool_calls_seen == [] and tools.calls == []


def test_unverified_booking_uses_the_existing_booking_verification():
    out = run(agent([[("create_appointment_request", {"slot_id": 41})]]), FakeTools(verified=False), "book 10 am",
              memory_with(slots=SLOT_MEMORY))
    assert out["next_agent"] == "patient_intake"
    assert out["workflow"]["resume_stage"] == "awaiting_verification_for_booking" and out["workflow"]["slot_id"] == 41


# ------------------------------------------------- deterministic turns
def test_buttons_choices_and_resumes_stay_deterministic():
    a = agent([])
    tools = FakeTools()
    assert run(a, tools, "", action={"type": "select_doctor", "doctor_id": 3}) is None
    assert run(a, tools, "2", {"stage": "selecting_doctor", "doctor_options": [3, 4]}) is None
    assert run(a, tools, "yes", {"stage": "awaiting_booking_confirmation", "appointment_id": 8}) is None
    assert run(a, tools, "ok", {"stage": "awaiting_verification_for_booking", "slot_id": 41}) is None
    assert a.llm.providers[0].tool_calls_seen == [] and tools.calls == []


def test_model_failure_falls_back_to_the_deterministic_flow():
    assert run(AppointmentAgent(None), FakeTools(), "heart doctor") is None  # no tool-capable LLM
    assert run(agent([""]), FakeTools(), "heart doctor") is None  # empty answer
    loop = [("search_doctors", {"query": "x"})]
    assert run(agent([loop, loop, loop]), FakeTools(), "heart doctor") is None  # going round in circles

"""Agentic Insurance and Follow-up agents (phase 5) with the scripted mock LLM and fake MCP tools."""
import asyncio

from app.agents.followup import FollowupAgent
from app.agents.insurance import InsuranceAgent
from app.integrations.llm.manager import LLMManager
from app.integrations.llm.providers import MockProvider
from app.mcp.client import ToolInfo, ToolResult

PROVIDERS = [{"name": "Aarogya Health Insurance", "code": "AAROGYA", "cashless_supported": True},
             {"name": "BlueLeaf Assurance", "code": "BLUELEAF", "cashless_supported": False}]
DOCS = [{"name": "Photo ID", "mandatory": True, "description": "Government ID"},
        {"name": "E-card", "mandatory": True, "description": "Insurance card"}]
ELIGIBLE = {"reference": "INS-ABC123", "provider": "Aarogya Health Insurance", "member_id_masked": "AR****5678",
            "status": "eligible", "needs_staff_review": False, "insurer_message": "Active",
            "coverage": {"plan": "Gold", "valid_until": "2027-03-31", "outpatient_consultation": True,
                         "cashless": True, "copay_percent": 10}, "missing_documents": []}


def appt(id_, doctor, dept, status="confirmed"):
    return {"id": id_, "reference": f"APT-00000{id_}", "status": status, "doctor_name": doctor, "department": dept,
            "start_time": "2026-12-31T10:00:00"}


APPTS = [appt(7, "Dr. Manoj Pillai", "General Medicine"), appt(9, "Dr. Kavya Iyer", "Dermatology"),
         appt(11, "Dr. Anika Rao", "Cardiology", status="held")]


def _schema(**props):
    return {"type": "object", "properties": {"auth_token": {"type": "string"}, **props}, "required": ["auth_token"]}


STR, INT = {"type": "string"}, {"type": "integer"}
CATALOG = {n: ToolInfo(n, "x", f"{n}.", s) for n, s in {
    "get_required_documents": _schema(provider=STR),
    "check_insurance_eligibility": _schema(provider=STR, member_id=STR),
    "submit_insurance_verification": _schema(reference=STR, note=STR),
    "get_patient_appointments": _schema(upcoming_only={"type": "boolean"}),
    "send_appointment_reminder": _schema(appointment_id=INT),
}.items()}


class FakeTools:
    def __init__(self, verified=True):
        self.catalog = CATALOG
        self.conversation_id = "conv-1"
        self.verified = verified
        self.calls = []

    def verification(self):
        return {"verified": self.verified}

    async def call(self, tool, **args):
        self.calls.append((tool, {k: v for k, v in args.items() if v is not None}))
        if tool == "get_required_documents":
            return ToolResult(True, data={"providers": PROVIDERS, "documents": DOCS if args.get("provider") else []})
        data = {"check_insurance_eligibility": ELIGIBLE, "get_patient_appointments": {"appointments": APPTS},
                "send_appointment_reminder": {"notifications": [{"recipient": "+91*******165", "status": "sent"}]}}
        return ToolResult(True, data=data.get(tool, {}))

    def names(self):
        return [c[0] for c in self.calls]


def run(agent_cls, script, message, tools=None, workflow=None, history=None, action=None):
    agent = agent_cls(LLMManager([MockProvider(tool_script=script)]))
    tools = tools or FakeTools()
    state = {"message": message, "workflow": workflow or {}, "action": action, "history": history or []}
    return asyncio.run(agent.run_agentic(state, tools)), tools


# ------------------------------------------------------------- insurance
def test_documents_question_is_answered_from_the_insurer_data():
    out, tools = run(InsuranceAgent, [[("get_required_documents", {"provider": "AAROGYA"})],
                                      "For Aarogya bring a photo ID and your e-card."],
                     "I have Aarogya, what do I need to bring?")
    assert out["response"] == "For Aarogya bring a photo ID and your e-card."
    assert tools.calls == [("get_required_documents", {"provider": "AAROGYA"})]


def test_eligibility_check_runs_through_the_existing_step_with_the_patients_member_id():
    out, tools = run(InsuranceAgent, [[("check_insurance_eligibility",
                                        {"provider": "Aarogya", "member_id": "AR-12345678"})]],
                     "I'm with Aarogya Health, member id AR-12345678. Am I covered for an OPD visit?")
    assert ("check_insurance_eligibility", {"provider": "AAROGYA", "member_id": "AR-12345678"}) in tools.calls
    assert "This confirms eligibility only" in out["response"] and out["ui"]["insurance_result"] == ELIGIBLE
    assert out["workflow"]["insurance_reference"] == "INS-ABC123"


def test_invented_member_id_or_unknown_insurer_is_not_checked():
    for args in ({"provider": "Aarogya", "member_id": "AR-99999999"}, {"provider": "Star Health", "member_id": "AR-12345678"}):
        out, tools = run(InsuranceAgent, [[("check_insurance_eligibility", args)]],
                         "Please check my Aarogya policy AR-12345678")
        assert "check_insurance_eligibility" not in tools.names()
        assert out["workflow"]["stage"] == "awaiting_insurance_details"  # the form asks for the details instead


def test_member_id_from_an_earlier_message_counts():
    history = [{"role": "user", "content": "My member ID is AR-12345678", "agent": None},
               {"role": "assistant", "content": "Which insurer are you with?", "agent": "insurance"}]
    _, tools = run(InsuranceAgent, [[("check_insurance_eligibility", {"provider": "Aarogya", "member_id": "AR12345678"})]],
                   "Aarogya", workflow={"stage": "awaiting_insurance_details"}, history=history)
    assert ("check_insurance_eligibility", {"provider": "AAROGYA", "member_id": "AR12345678"}) in tools.calls


def test_unverified_patient_is_verified_before_any_check():
    out, tools = run(InsuranceAgent, [[("check_insurance_eligibility", {"provider": "Aarogya", "member_id": "AR-12345678"})]],
                     "Check Aarogya AR-12345678", tools=FakeTools(verified=False))
    assert out["next_agent"] == "patient_intake" and "check_insurance_eligibility" not in tools.names()
    assert out["workflow"]["resume_stage"] == "awaiting_verification_for_insurance"


def test_clarifying_question_keeps_the_insurance_step():
    out, _ = run(InsuranceAgent, ["Which insurer are you with?"], "My member ID is AR-12345678, am I covered?")
    assert out["response"] == "Which insurer are you with?" and out["workflow"]["stage"] == "awaiting_insurance_details"


def test_claim_approval_wording_or_unsupported_statements_fall_back():
    assert run(InsuranceAgent, [[("get_required_documents", {})], "Your claim is approved."], "claim?")[0] is None
    assert run(InsuranceAgent, ["We accept every insurer."], "Do you take all insurers.")[0] is None


def test_insurance_buttons_and_resume_stay_deterministic():
    assert run(InsuranceAgent, [], "", action={"type": "insurance_check"})[0] is None
    assert run(InsuranceAgent, [], "ok", workflow={"stage": "awaiting_verification_for_insurance"})[0] is None


# ------------------------------------------------------------- follow-up
def test_model_picks_the_appointment_the_patient_means():
    out, tools = run(FollowupAgent, [[("get_patient_appointments", {})], [("send_appointment_reminder", {"appointment_id": "9"})]],
                     "Remind me about my skin doctor visit")
    assert tools.calls[-1] == ("send_appointment_reminder", {"appointment_id": 9})
    assert "APT-000009" in out["response"] and "Dr. Kavya Iyer" in out["response"]


def test_reminder_only_for_the_patients_own_confirmed_appointments():
    for wanted in (11, 99):  # held, not confirmed / not the patient's
        out, tools = run(FollowupAgent, [[("send_appointment_reminder", {"appointment_id": wanted})]], "remind me")
        assert out is None and "send_appointment_reminder" not in tools.names()


def test_followup_question_and_deterministic_cases():
    out, tools = run(FollowupAgent, [[("get_patient_appointments", {})], "Which one: General Medicine or Dermatology?"],
                     "remind me about my appointment")
    assert out["status"] == "awaiting_input" and "send_appointment_reminder" not in tools.names()
    assert run(FollowupAgent, [], "remind me", tools=FakeTools(verified=False))[0] is None
    assert run(FollowupAgent, [], "", action={"type": "send_reminder", "appointment_id": 7})[0] is None

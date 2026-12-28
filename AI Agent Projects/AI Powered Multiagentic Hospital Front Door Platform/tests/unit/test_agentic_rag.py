"""Agentic Hospital RAG (phase 4): the model chooses searches; code decides what counts as grounded."""
import asyncio

from app.agents.hospital_rag import HospitalRagAgent
from app.integrations.llm.manager import LLMManager
from app.integrations.llm.providers import MockProvider
from app.mcp.client import ToolInfo, ToolResult
from app.rag.answering import NO_ANSWER


def chunk(text, similarity, section="Visiting hours", source="faq/visiting.md", doc_type="faq"):
    return {"text": f"Visiting / {section}\n{text}", "source": source, "title": "Visiting the hospital",
            "section": section, "doc_type": doc_type, "similarity": similarity, "score": similarity}


ICU = chunk("ICU visiting hours are 11:00-11:30 and 17:00-17:30, one visitor at a time.", 0.71, "ICU visits")
WEAK = chunk("Parking is at Gate 2.", 0.12, "Parking")
REFUND = chunk("Refunds for cancelled appointments are made within 7 days.", 0.66, "Refunds",
               "policy/cancellation.md", "policy")


def _schema(**props):
    return {"type": "object", "properties": {"auth_token": {"type": "string"}, **props}, "required": ["auth_token"]}


STR = {"type": "string"}
CATALOG = {n: ToolInfo(n, "hospital", f"{n}.", s) for n, s in {
    "search_hospital_faq": _schema(query=STR, top_k={"type": "integer"}),
    "search_hospital_policy": _schema(query=STR, top_k={"type": "integer"}),
    "get_hospital_hours": _schema(service=STR),
    "get_hospital_location": _schema(),
    "get_department_information": _schema(department_name=STR),
    "search_doctors": _schema(query=STR),  # not a hospital_rag tool
}.items()}


class FakeTools:
    def __init__(self, faq=None, policy=None):
        self.catalog = CATALOG
        self.conversation_id = "conv-1"
        self.results = {"search_hospital_faq": {"chunks": faq if faq is not None else [ICU]},
                        "search_hospital_policy": {"chunks": policy if policy is not None else [REFUND]},
                        "get_hospital_hours": {"opd": "Mon-Sat 08:00-20:00", "sunday": "09:00-13:00"}}
        self.calls = []

    def verification(self):
        return {"verified": False}

    async def call(self, tool, **args):
        self.calls.append((tool, args))
        return ToolResult(True, data=self.results.get(tool, {}))


def run(script, message, tools=None, history=None, intent="hospital_info", action=None):
    agent = HospitalRagAgent(LLMManager([MockProvider(tool_script=script)]))
    tools = tools or FakeTools()
    state = {"message": message, "workflow": {}, "action": action, "intent": intent, "history": history or []}
    return asyncio.run(agent.run_agentic(state, tools)), tools, agent


def test_model_searches_and_the_answer_cites_only_qualifying_chunks():
    out, tools, _ = run([[("search_hospital_faq", {"query": "ICU visiting hours"})],
                         "ICU visits are 11:00-11:30 and 17:00-17:30."], "When can I visit my father in the ICU?",
                        FakeTools(faq=[ICU, WEAK]))
    assert out["response"] == "ICU visits are 11:00-11:30 and 17:00-17:30."
    assert [s["section"] for s in out["sources"]] == ["ICU visits"]  # the weak chunk is not a source
    assert out["rag"]["grounded"] and out["rag"]["mode"] == "agentic"
    assert tools.calls == [("search_hospital_faq", {"query": "ICU visiting hours"})]
    assert [s.get("tool") for s in out["agent_steps"]] == ["search_hospital_faq", None]


def test_model_can_rephrase_and_search_another_source():
    out, tools, _ = run([[("search_hospital_faq", {"query": "money back"})],
                         [("search_hospital_policy", {"query": "refund cancelled appointment"})],
                         "Refunds are made within 7 days."], "Do I get my money back if I cancel?",
                        FakeTools(faq=[WEAK]))
    assert [c[0] for c in tools.calls] == ["search_hospital_faq", "search_hospital_policy"]
    assert out["sources"][0]["doc_type"] == "policy" and "7 days" in out["response"]


def test_structured_facts_are_a_source():
    out, _, _ = run([[("get_hospital_hours", {"service": "opd"})], "The OPD is open Mon-Sat 08:00-20:00."],
                    "What are the OPD timings?")
    assert out["sources"] == [{"title": "Hospital profile", "section": "Hours", "source": "hospital database",
                               "doc_type": "profile", "score": 1.0}]


def test_nothing_relevant_found_offers_staff_instead_of_an_answer():
    out, _, _ = run([[("search_hospital_faq", {"query": "helipad"})], "We have a helipad on the roof."],
                    "Do you have a helipad?", FakeTools(faq=[WEAK]))
    assert out["response"] == NO_ANSWER and out["sources"] == []  # the model's unsupported claim is dropped
    assert out["workflow"]["stage"] == "offered_handoff" and out["rag"]["grounded"] is False


def test_cannot_verify_from_the_model_offers_staff():
    out, _, _ = run([[("search_hospital_faq", {"query": "x"})], "CANNOT_VERIFY"], "Something odd?")
    assert out["response"] == NO_ANSWER and out["status"] == "awaiting_input"


def test_refusing_without_searching_lets_the_deterministic_flow_search():
    # live run: qwen3 answered CANNOT_VERIFY for "Do you have a helipad?" without any search
    out, tools, _ = run(["CANNOT_VERIFY"], "Do you have a helipad for air ambulances?")
    assert out is None and tools.calls == []


def test_answer_without_any_tool_falls_back_to_the_deterministic_flow():
    out, tools, _ = run(["Visiting hours are 9 to 5."], "What are the visiting hours?")
    assert out is None and tools.calls == []


def test_follow_up_uses_the_shared_conversation():
    history = [{"role": "user", "content": "What are the OPD timings?", "agent": None},
               {"role": "assistant", "content": "The OPD is open Mon-Sat 08:00-20:00.", "agent": "hospital_rag"}]
    _, _, agent = run([[("get_hospital_hours", {"service": "opd"})], "On Sundays it is open 09:00-13:00."],
                      "and on Sundays?", history=history)
    sent = agent.llm.providers[0].tool_calls_seen[0]
    assert sent[1].content == "What are the OPD timings?" and sent[-1].content == "and on Sundays?"


def test_other_agents_tools_are_refused():
    out, tools, _ = run([[("search_doctors", {"query": "cardiology"})], [("search_hospital_faq", {"query": "icu"})],
                         "ICU visits are twice a day."], "ICU visits?")
    assert [c[0] for c in tools.calls] == ["search_hospital_faq"] and out["agent_steps"][0]["code"] == "TOOL_NOT_ALLOWED"


def test_greetings_buttons_and_failures_stay_deterministic():
    assert run([], "hello", intent="greeting")[0] is None
    assert run([], "", action={"type": "request_human"})[0] is None
    assert run([""], "What are the visiting hours?")[0] is None  # empty model answer
    assert asyncio.run(HospitalRagAgent(None).run_agentic(
        {"message": "hours?", "workflow": {}, "intent": "hospital_info"}, FakeTools())) is None

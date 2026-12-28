"""Agentic foundation: provider tool calling, tool lists, runtime loop, confirmation gate, fallback switch.

No real LLM: providers are exercised against simulated HTTP responses and the runtime uses the scripted mock.
"""
import asyncio
import json

import httpx
import pytest

from app.agents.runtime import AgentRuntime, AgentSpec, PendingAction, agentic_enabled, compact
from app.agents.toolkit import clean_schema, sanitize_arguments, tool_specs_for
from app.core.config import get_settings
from app.integrations.llm.base import LLMMessage, LLMProvider, LLMResponse, ToolCall, ToolSpec
from app.integrations.llm.manager import LLMManager
from app.integrations.llm.providers import AnthropicProvider, MockProvider, OllamaProvider, OpenAICompatibleProvider
from app.mcp.client import ToolInfo, ToolResult

SPEC = ToolSpec("search_doctors", "Find doctors", {"type": "object", "properties": {"query": {"type": "string"}},
                                                   "required": ["query"]})


# ------------------------------------------------------------- providers
def test_ollama_tool_calls_and_payload():
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": "", "tool_calls": [
            {"function": {"name": "search_doctors", "arguments": {"query": "cardio"}}}]}})

    p = OllamaProvider("qwen3:8b", 5, 0, base_url="http://x", transport=httpx.MockTransport(handler))
    msgs = [LLMMessage("user", "heart doctor"),
            LLMMessage("assistant", "", tool_calls=(ToolCall("c1", "search_doctors", {"query": "x"}),)),
            LLMMessage("tool", '{"ok": true}', tool_call_id="c1", name="search_doctors")]
    resp = asyncio.run(p.complete_tools(msgs, [SPEC]))
    assert resp.tool_calls[0].name == "search_doctors" and resp.tool_calls[0].arguments == {"query": "cardio"}
    assert seen["think"] is False and seen["tools"][0]["function"]["name"] == "search_doctors"
    assert seen["messages"][1]["tool_calls"][0]["function"]["arguments"] == {"query": "x"}
    assert seen["messages"][2]["tool_name"] == "search_doctors"


def test_ollama_llama_has_no_think_flag():
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": "hello"}})

    p = OllamaProvider("llama3.1:latest", 5, 0, base_url="http://x", transport=httpx.MockTransport(handler))
    assert asyncio.run(p.complete([LLMMessage("user", "hi")])).text == "hello" and "think" not in seen


def test_openai_compatible_tool_calls_with_json_string_arguments():
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": None, "tool_calls": [
            {"id": "call_9", "type": "function",
             "function": {"name": "search_doctors", "arguments": '{"query": "ent"}'}}]}}]})

    p = OpenAICompatibleProvider("m", 5, 0, base_url="https://x.test", api_key="k",
                                 transport=httpx.MockTransport(handler))
    resp = asyncio.run(p.complete_tools([LLMMessage("tool", "{}", tool_call_id="call_1", name="t")], [SPEC]))
    assert resp.tool_calls == [ToolCall("call_9", "search_doctors", {"query": "ent"})] and resp.text == ""
    assert seen["messages"][0] == {"role": "tool", "tool_call_id": "call_1", "content": "{}"}
    assert seen["tool_choice"] == "auto"


def test_anthropic_tool_use_and_grouped_tool_results():
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"content": [{"type": "text", "text": "Let me check."},
                                                     {"type": "tool_use", "id": "tu_1", "name": "search_doctors",
                                                      "input": {"query": "derma"}}]})

    p = AnthropicProvider("claude", 5, 0, base_url="https://x.test", api_key="k", transport=httpx.MockTransport(handler))
    calls = (ToolCall("a", "t1", {}), ToolCall("b", "t2", {}))
    msgs = [LLMMessage("system", "sys"), LLMMessage("user", "q"), LLMMessage("assistant", "", tool_calls=calls),
            LLMMessage("tool", "r1", tool_call_id="a"), LLMMessage("tool", "r2", tool_call_id="b")]
    resp = asyncio.run(p.complete_tools(msgs, [SPEC]))
    assert resp.text == "Let me check." and resp.tool_calls[0].arguments == {"query": "derma"}
    assert seen["system"] == "sys" and seen["tools"][0]["input_schema"] == SPEC.parameters
    assert [b["tool_use_id"] for b in seen["messages"][2]["content"]] == ["a", "b"]  # one user turn for both


def test_invalid_tool_arguments_raise_llm_error():
    def handler(request):
        return httpx.Response(200, json={"choices": [{"message": {"tool_calls": [
            {"id": "c", "function": {"name": "x", "arguments": "{not json"}}]}}]})

    p = OpenAICompatibleProvider("m", 5, 0, base_url="https://x.test", api_key="k",
                                 transport=httpx.MockTransport(handler))
    from app.integrations.llm.base import LLMError

    with pytest.raises(LLMError):
        asyncio.run(p.complete_tools([LLMMessage("user", "q")], [SPEC]))


# ------------------------------------------------------------- manager
class NoTools(LLMProvider):
    name, external = "plain", False

    async def complete(self, messages, json_mode=False, max_tokens=600):
        return LLMResponse("x", self.name, self.model)


def test_manager_uses_the_first_provider_that_supports_tools():
    mock = MockProvider(tool_script=["done"])
    mgr = LLMManager([NoTools("m", 1, 0), mock])
    assert mgr.supports_tools
    assert asyncio.run(mgr.complete_tools([LLMMessage("user", "q")], [SPEC])).text == "done"
    assert not LLMManager([NoTools("m", 1, 0), MockProvider()]).supports_tools  # unscripted mock: no tools


def test_manager_keeps_tool_fields_when_masking_and_drops_orphan_results():
    seen = []

    class Ext(MockProvider):
        external = True

        async def complete_tools(self, messages, tools, max_tokens=600, timeout=None):
            seen.extend(messages)
            return LLMResponse("ok", "ext", "m")

    mgr = LLMManager([Ext(tool_script=[])], masker=lambda t: t.replace("9966697165", "**********"),
                     max_input_chars=60)
    msgs = [LLMMessage("system", "s"), LLMMessage("tool", "x" * 40, tool_call_id="old", name="t"),
            LLMMessage("user", "call me on 9966697165")]
    asyncio.run(mgr.complete_tools(msgs, [SPEC]))
    assert [m.role for m in seen] == ["system", "user"]  # the trimmed tool result had no call left
    assert "9966697165" not in seen[-1].content


# -------------------------------------------------------------- toolkit
def _catalog():
    schema = {"type": "object", "properties": {
        "auth_token": {"type": "string", "title": "Auth Token"},
        "appointment_id": {"type": "integer", "minimum": 1, "title": "Appointment Id"},
        "reason": {"anyOf": [{"type": "string", "maxLength": 200}, {"type": "null"}], "default": None},
        "approval_id": {"anyOf": [{"type": "integer"}, {"type": "null"}]}},
        "required": ["auth_token", "appointment_id"]}
    tools = {n: ToolInfo(n, "appointment", f"{n} description", {"type": "object", "properties": {
        "auth_token": {"type": "string"}, "query": {"type": "string"}}, "required": ["auth_token"]})
             for n in ("search_doctors", "get_available_slots", "search_hospital_faq", "create_appointment_request")}
    tools["cancel_appointment"] = ToolInfo("cancel_appointment", "appointment", "Cancel one appointment.\n\nMore.",
                                           schema)
    return tools


def test_schema_hides_platform_arguments_and_simplifies_optional_types():
    params = clean_schema(_catalog()["cancel_appointment"].input_schema)
    assert set(params["properties"]) == {"appointment_id", "reason"}
    assert params["required"] == ["appointment_id"]
    assert params["properties"]["reason"] == {"type": "string", "maxLength": 200, "default": None}
    assert "title" not in params["properties"]["appointment_id"]


def test_agents_only_get_their_allow_listed_tools():
    names = [t.name for t in tool_specs_for("appointment", _catalog())]
    assert "search_doctors" in names and "cancel_appointment" in names and "search_hospital_faq" not in names
    assert [t.name for t in tool_specs_for("hospital_rag", _catalog())] == ["search_hospital_faq"]
    narrowed = tool_specs_for("appointment", _catalog(), include={"search_doctors"})
    assert [t.name for t in narrowed] == ["search_doctors"]
    desc = {t.name: t.description for t in tool_specs_for("appointment", _catalog())}
    assert desc["cancel_appointment"] == "Cancel one appointment."


def test_sanitize_drops_hidden_and_unknown_arguments():
    spec = tool_specs_for("appointment", _catalog(), include={"cancel_appointment"})[0]
    args = sanitize_arguments({"appointment_id": 5, "approval_id": 9, "auth_token": "x", "patient_id": 3,
                               "reason": None}, spec)
    assert args == {"appointment_id": 5}


# -------------------------------------------------------------- runtime
class FakeTools:
    """Stands in for AgentTools: a tool catalog plus recorded calls with canned results."""

    def __init__(self, results: dict | None = None):
        self.catalog = _catalog()
        self.calls: list[tuple[str, dict]] = []
        self.results = results or {}
        self.conversation_id = "conv-1"

    async def call(self, tool, **args):
        self.calls.append((tool, args))
        res = self.results.get(tool, {"ok": True})
        return res if isinstance(res, ToolResult) else ToolResult(True, data=res)


SPEC_APPT = AgentSpec("appointment", "You book appointments.",
                      confirm_tools={"cancel_appointment": "cancel this appointment",
                                     "create_appointment_request": "hold this time"})


def runtime(script, **overrides) -> AgentRuntime:
    s = get_settings().model_copy(update=overrides)
    return AgentRuntime(LLMManager([MockProvider(tool_script=script)]), s)


def test_llm_chooses_a_tool_then_answers_from_its_result():
    tools = FakeTools({"search_doctors": {"doctors": [{"id": 7, "full_name": "Dr. Neha Kapoor"}]}})
    rt = runtime([[("search_doctors", {"query": "cardiology"})], "Dr. Neha Kapoor is available."])
    res = asyncio.run(rt.run(SPEC_APPT, tools, "I need a heart doctor", context="Today is Monday."))
    assert res.ok and res.stop == "answered" and res.text == "Dr. Neha Kapoor is available."
    assert tools.calls == [("search_doctors", {"query": "cardiology"})]
    assert res.last("search_doctors").result.data["doctors"][0]["id"] == 7
    assert [s.get("tool") for s in res.steps] == ["search_doctors", None] and res.steps[-1]["answer"]
    seen = rt.llm.providers[0].tool_calls_seen
    assert "Today is Monday." in seen[0][0].content and seen[1][-1].role == "tool"  # result fed back to the LLM


def test_tools_outside_the_allow_list_are_refused():
    tools = FakeTools()
    rt = runtime([[("search_hospital_faq", {"query": "fees"})], "Sorry."])
    res = asyncio.run(rt.run(SPEC_APPT, tools, "fees?"))
    assert tools.calls == [] and res.steps[0]["code"] == "TOOL_NOT_ALLOWED" and res.text == "Sorry."


def test_state_changing_tools_wait_for_confirmation_and_run_exactly_once_confirmed():
    tools = FakeTools({"cancel_appointment": {"appointment": {"status": "cancelled"}}})
    rt = runtime([[("cancel_appointment", {"appointment_id": 42, "approval_id": 999, "reason": "travel"})]])
    res = asyncio.run(rt.run(SPEC_APPT, tools, "cancel the orthopedic one"))
    assert res.stop == "needs_confirmation" and tools.calls == []  # nothing executed by the LLM
    assert res.pending.tool == "cancel_appointment"
    assert res.pending.arguments == {"appointment_id": 42, "reason": "travel"}  # approval_id stripped
    stored = PendingAction.from_dict(json.loads(json.dumps(res.pending.to_dict())))  # survives the workflow state
    out = asyncio.run(rt.execute_pending(SPEC_APPT, stored, tools))
    assert out.result.ok and tools.calls == [("cancel_appointment", {"appointment_id": 42, "reason": "travel"})]


def test_pending_action_from_another_agent_or_tool_is_refused():
    tools = FakeTools()
    rt = runtime([])
    for pending in (PendingAction("cancel_appointment", {"appointment_id": 1}, "insurance"),
                    PendingAction("search_doctors", {"query": "x"}, "appointment")):
        out = asyncio.run(rt.execute_pending(SPEC_APPT, pending, tools))
        assert not out.result.ok and out.result.code == "TOOL_NOT_ALLOWED"
    assert tools.calls == []


def test_code_owned_arguments_override_the_model():
    tools = FakeTools()
    spec = AgentSpec("appointment", "x", include={"search_doctors"}, injected=lambda t: {"query": "from code"})
    asyncio.run(runtime([[("search_doctors", {"query": "from model"})], "ok"]).run(spec, tools, "q"))
    assert tools.calls == [("search_doctors", {"query": "from code"})]


def test_repeated_identical_calls_are_refused_and_loops_stop():
    tools = FakeTools()
    call = [("search_doctors", {"query": "ent"})]
    res = asyncio.run(runtime([call, call, call]).run(SPEC_APPT, tools, "ent"))
    assert len(tools.calls) == 1 and res.stop == "loop" and res.steps[1]["code"] == "DUPLICATE_CALL"


def test_step_limit():
    tools = FakeTools()
    script = [[("search_doctors", {"query": f"q{i}"})] for i in range(10)]
    res = asyncio.run(runtime(script, agent_max_steps=3).run(SPEC_APPT, tools, "q"))
    assert res.stop == "max_steps" and len(tools.calls) == 3 and not res.ok


def test_timeout_falls_back():
    class Slow(MockProvider):
        async def complete_tools(self, messages, tools, max_tokens=600, timeout=None):
            await asyncio.sleep(5)

    s = get_settings().model_copy(update={"agent_timeout_seconds": 0.2})
    res = asyncio.run(AgentRuntime(LLMManager([Slow(tool_script=[])]), s).run(SPEC_APPT, FakeTools(), "q"))
    assert res.stop == "timeout" and not res.ok


def test_no_tool_capable_llm_means_unavailable():
    rt = AgentRuntime(LLMManager([MockProvider()]))
    assert not rt.available
    assert asyncio.run(rt.run(SPEC_APPT, FakeTools(), "q")).stop == "llm_unavailable"


def test_tool_errors_are_reported_to_the_llm_not_raised():
    tools = FakeTools({"search_doctors": ToolResult(False, error={"code": "MCP_UNAVAILABLE", "message": "down"})})
    rt = runtime([[("search_doctors", {"query": "x"})], "The service is busy, please try again."])
    res = asyncio.run(rt.run(SPEC_APPT, tools, "q"))
    fed_back = json.loads(rt.llm.providers[0].tool_calls_seen[1][-1].content)
    assert fed_back == {"ok": False, "error": {"code": "MCP_UNAVAILABLE", "message": "down"}} and res.ok


def test_compact_keeps_results_small():
    big = {"doctors": [{"id": i, "bio": "x" * 1000} for i in range(50)]}
    text = compact({"ok": True, "data": big}, 1500)
    assert len(text) <= 1500 and '"id": 0' in text


# ----------------------------------------------------------- the switch
def test_agentic_mode_is_off_by_default_and_per_agent():
    s = get_settings().model_copy()
    assert not agentic_enabled("appointment", s)
    s.agent_mode, s.agentic_agents = "agentic", "appointment, hospital_rag"
    assert agentic_enabled("appointment", s) and not agentic_enabled("insurance", s)
    s.agentic_agents = "all"
    assert agentic_enabled("insurance", s)


def test_graph_falls_back_to_the_deterministic_agent(monkeypatch):
    from app.agents.base import Agent
    from app.orchestrator import graph

    class Demo(Agent):
        name, supports_agentic = "appointment", True

        async def run_agentic(self, state, tools):
            raise RuntimeError("model broke")

        async def run(self, state, tools):
            return {"response": "deterministic answer", "status": "completed", "next_agent": None}

    class Gw:
        def for_agent(self, name):
            return None

    monkeypatch.setattr(get_settings(), "agent_mode", "agentic")
    monkeypatch.setattr(get_settings(), "agentic_agents", "appointment")
    node = graph.make_agent_node(Demo(LLMManager([MockProvider(tool_script=[])])))
    out = asyncio.run(node({"hops": 0}, {"configurable": {"gateway": Gw()}}))
    assert out["response"] == "deterministic answer" and out["agent_trace"] == ["appointment"]


def test_tool_calls_get_their_own_longer_timeout():
    seen = {}

    class Recorder(MockProvider):
        async def complete_tools(self, messages, tools, max_tokens=600, timeout=None):
            seen["timeout"] = timeout
            return LLMResponse("ok", "mock", "m")

    s = get_settings().model_copy(update={"agent_llm_timeout_seconds": 111, "agent_timeout_seconds": 500})
    asyncio.run(AgentRuntime(LLMManager([Recorder(tool_script=[])]), s).run(SPEC_APPT, FakeTools(), "q"))
    assert seen["timeout"] == 111


def test_ollama_uses_the_per_call_timeout():
    seen = {}

    class Capture(httpx.MockTransport):
        def __init__(self):
            super().__init__(lambda r: httpx.Response(200, json={"message": {"content": "hi"}}))

        async def handle_async_request(self, request):
            seen["timeout"] = request.extensions.get("timeout", {}).get("read")
            return await super().handle_async_request(request)

    p = OllamaProvider("qwen3:8b", 30, 0, base_url="http://x", transport=Capture())
    asyncio.run(p.complete_tools([LLMMessage("user", "q")], [SPEC], timeout=120))
    assert seen["timeout"] == 120

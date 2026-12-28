"""Answer cache and startup warm-up (no real LLM: a counting fake provider)."""
import pytest

from app.integrations.llm.base import LLMProvider, LLMResponse
from app.integrations.llm.manager import LLMManager
from app.mcp.client import ToolResult
from app.rag import answering
from app.rag.answering import AnswerCache, GroundedAnswer, answer_cache, compose_answer, reset_answer_cache
from app.rag.warmup import warm_up, warmup_status


class CountingProvider(LLMProvider):
    """Non-mock provider (so compose_answer uses it) that returns canned text and counts calls."""

    name = "fake-local"
    external = False

    def __init__(self, text="Greenfield has Cardiology and Neurology departments."):
        super().__init__("fake-model", 1, 0)
        self.text = text
        self.calls = 0
        self.prompts: list[str] = []

    async def complete(self, messages, json_mode=False, max_tokens=600):
        self.calls += 1
        self.prompts.append(messages[-1].content)
        return LLMResponse(text=self.text, provider=self.name, model=self.model)


def _chunk(text, section="Departments", score=0.8):
    return {"text": f"Departments / {section}\n{text}", "similarity": score, "score": score,
            "title": "Departments", "section": section, "source": "hospital_faqs/departments.md",
            "doc_type": "faq"}


def _retrieval(*chunks):
    return {"chunks": list(chunks), "confidence": chunks[0]["score"] if chunks else 0.0, "sufficient": True}


@pytest.fixture(autouse=True)
def _fresh_cache():
    reset_answer_cache()
    yield
    reset_answer_cache()


async def test_same_question_same_content_hits_cache():
    p = CountingProvider()
    llm = LLMManager([p])
    r = _retrieval(_chunk("We have Cardiology and Neurology."))
    a1 = await compose_answer("What departments are available?", r, llm, 0.35)
    a2 = await compose_answer("  what departments are AVAILABLE ", r, llm, 0.35)
    assert p.calls == 1
    assert a1.mode == a2.mode == "llm" and a1.text == a2.text and a2.sources == a1.sources
    assert answer_cache().stats()["hits"] == 1


async def test_changed_document_text_is_a_cache_miss():
    """Editing a document changes chunk text, so the old answer is never reused."""
    p = CountingProvider()
    llm = LLMManager([p])
    await compose_answer("What departments are available?", _retrieval(_chunk("Cardiology only.")), llm, 0.35)
    await compose_answer("What departments are available?", _retrieval(_chunk("Cardiology and Dental.")), llm, 0.35)
    assert p.calls == 2


async def test_different_llm_is_a_cache_miss():
    r = _retrieval(_chunk("Cardiology."))
    p1, p2 = CountingProvider(), CountingProvider()
    p2.model = "other-model"
    await compose_answer("Departments?", r, LLMManager([p1]), 0.35)
    await compose_answer("Departments?", r, LLMManager([p2]), 0.35)
    assert p1.calls == p2.calls == 1


async def test_cached_answer_cannot_be_mutated_by_caller():
    llm = LLMManager([CountingProvider()])
    r = _retrieval(_chunk("Cardiology."))
    a1 = await compose_answer("Departments?", r, llm, 0.35)
    a1.sources[0]["title"] = "tampered"
    a2 = await compose_answer("Departments?", r, llm, 0.35)
    assert a2.sources[0]["title"] == "Departments"


async def test_llm_failure_is_not_cached():
    p = CountingProvider(text="")  # empty output -> extractive fallback
    llm = LLMManager([p])
    r = _retrieval(_chunk("Cardiology."))
    a = await compose_answer("Departments?", r, llm, 0.35)
    assert a.mode == "extractive"
    await compose_answer("Departments?", r, llm, 0.35)
    assert p.calls == 2 and answer_cache().stats()["size"] == 0


async def test_refusal_from_llm_is_cached_and_stays_ungrounded():
    p = CountingProvider(text="CANNOT_VERIFY")
    llm = LLMManager([p])
    r = _retrieval(_chunk("Cardiology."))
    a1 = await compose_answer("Is there a helipad?", r, llm, 0.35)
    a2 = await compose_answer("Is there a helipad?", r, llm, 0.35)
    assert not a1.grounded and not a2.grounded and a2.text == answering.NO_ANSWER and p.calls == 1


async def test_only_top_context_chunks_are_sent(monkeypatch):
    p = CountingProvider()
    llm = LLMManager([p])
    chunks = [_chunk(f"Fact number {i}.", section=f"S{i}", score=0.9 - i * 0.01) for i in range(5)]
    await compose_answer("Departments?", _retrieval(*chunks), llm, 0.35)
    prompt = p.prompts[0]
    assert "Fact number 2." in prompt and "Fact number 3." not in prompt  # default rag_llm_context_chunks=3


async def test_mock_llm_bypasses_cache():
    from app.integrations.llm.providers import MockProvider

    a = await compose_answer("Departments?", _retrieval(_chunk("Cardiology.")), LLMManager([MockProvider()]), 0.35)
    assert a.mode == "extractive" and answer_cache().stats()["size"] == 0


def test_lru_eviction_and_ttl():
    now = [0.0]
    c = AnswerCache(max_size=2, ttl_seconds=10, clock=lambda: now[0])
    ans = GroundedAnswer("x", [], True, 0.9, "llm")
    c.put("a", ans); c.put("b", ans); c.get("a"); c.put("c", ans)  # "b" is least recently used
    assert c.get("b") is None and c.get("a") is not None and c.get("c") is not None
    now[0] = 11
    assert c.get("a") is None and c.stats()["size"] == 1


def test_zero_size_disables_cache():
    c = AnswerCache(max_size=0, ttl_seconds=10)
    c.put("a", GroundedAnswer("x"))
    assert c.get("a") is None


class FakeMCP:
    def __init__(self):
        self.calls = []

    async def call_tool(self, tool, arguments, principal, timeout=None):
        self.calls.append((tool, principal.role, principal.patient_id))
        return ToolResult(ok=True, data=_retrieval(_chunk("We have Cardiology and Neurology.")))


async def test_warmup_fills_cache_for_the_real_request_path():
    from app.agents.hospital_rag import HospitalRagAgent
    from app.orchestrator.tools import AgentTools

    p = CountingProvider()
    llm = LLMManager([p])
    mcp = FakeMCP()
    await warm_up(mcp, llm, ["What departments are available?"])
    assert warmup_status()["state"] == "done" and p.calls == 1
    assert all(role == "anonymous" and pid is None for _, role, pid in mcp.calls)

    # A visitor asking the same question afterwards is answered from the cache.
    class Gw:
        async def call(self, agent, tool, **args):
            return await mcp.call_tool(tool, args, type("P", (), {"role": "anonymous", "patient_id": None})())

    out = await HospitalRagAgent(llm).run({"message": "What departments are available?", "workflow": {}},
                                          AgentTools(Gw(), "hospital_rag"))
    assert p.calls == 1 and out["rag"]["mode"] == "llm"


async def test_warmup_loads_model_and_retries_a_failed_question():
    class SlowStart(CountingProvider):
        warmed = 0

        async def warm(self, timeout=180.0):
            self.warmed += 1
            return True

        async def complete(self, messages, json_mode=False, max_tokens=600):
            self.calls += 1
            text = "" if self.calls == 1 else self.text  # first call fails (e.g. model still loading)
            return LLMResponse(text=text, provider=self.name, model=self.model)

    p = SlowStart()
    await warm_up(FakeMCP(), LLMManager([p]), ["What departments are available?"])
    st = warmup_status()
    assert p.warmed == 1 and p.calls == 2
    assert st["state"] == "done" and st["cached"] == 1 and st["model_loaded"] is True


async def test_warmup_skipped_for_mock_llm():
    from app.integrations.llm.providers import MockProvider

    mcp = FakeMCP()
    await warm_up(mcp, LLMManager([MockProvider()]))
    assert warmup_status()["state"] == "skipped" and mcp.calls == []


def test_ollama_payload_has_keep_alive():
    import json

    import httpx

    from app.core.config import get_settings
    from app.integrations.llm.base import LLMMessage
    from app.integrations.llm.manager import build_provider

    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": "hi"}})

    prov = build_provider("ollama", get_settings(), transport=httpx.MockTransport(handler))
    import asyncio

    asyncio.run(prov.complete([LLMMessage("user", "hello")]))
    assert seen["keep_alive"] == get_settings().ollama_keep_alive == "30m"

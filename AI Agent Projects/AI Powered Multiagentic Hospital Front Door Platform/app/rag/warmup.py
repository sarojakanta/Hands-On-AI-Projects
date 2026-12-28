"""Background warm-up: pre-answer common visitor questions after API startup.

Runs the same Hospital RAG agent code path a visitor's message takes (MCP retrieval, merge,
LLM composition), so the answers land in the answer cache under the exact keys a real request
will look up. It also loads the local LLM into memory. Nothing is written to conversations.
"""
import asyncio
import time

from app.core.logging import get_logger
from app.integrations.llm.manager import LLMManager
from app.mcp.client import MCPClient
from app.orchestrator.tools import ToolGateway
from app.rag.answering import answer_cache
from app.security.authorization import Principal

log = get_logger(__name__)

# Sample questions shown in the patient portal plus the most common FAQ topics. Order = priority.
WARMUP_QUESTIONS = [
    "What departments are available?",
    "What are your hospital timings?",
    "Do you accept health insurance?",
    "What is the consultation fee?",
    "What are the visiting hours?",
    "What payment methods do you accept?",
]

_status: dict = {"state": "not_started", "done": 0, "cached": 0, "total": len(WARMUP_QUESTIONS), "seconds": None}


def warmup_status() -> dict:
    return {**_status, "cache": answer_cache().stats()}


class _WarmupGateway(ToolGateway):
    """Anonymous principal with no backing session: the same rights as an unverified visitor."""

    def principal(self, agent: str) -> Principal:
        return Principal(session_id=self.session_id, agent=agent, role="anonymous")

    def verification(self) -> dict:
        return {"verified": False}


async def _answer(agent, gateway, question: str) -> bool:
    """Run one question through the agent; True when the answer is now cached."""
    before = answer_cache().stats()["size"]
    try:
        out = await agent.run({"message": question, "intent": "hospital_info", "workflow": {}},
                              gateway.for_agent(agent.name))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # warm-up must never take the API down
        log.warning("Warm-up question failed: %s", type(exc).__name__)
        return False
    return (out.get("rag") or {}).get("mode") == "llm" or answer_cache().stats()["size"] > before


async def warm_up(mcp: MCPClient, llm: LLMManager, questions: list[str] | None = None,
                  keep_warm_seconds: float = 0) -> None:
    """Load the model, pre-answer ``questions`` (retrying failures once), then optionally keep the model loaded."""
    from app.agents.hospital_rag import HospitalRagAgent  # local import: agents import orchestrator modules

    questions = list(questions or WARMUP_QUESTIONS)
    if llm.is_mock:
        _status.update(state="skipped", total=len(questions))
        return
    _status.update(state="loading_model", done=0, cached=0, total=len(questions))
    started = time.perf_counter()
    try:
        _status["model_loaded"] = await llm.warm()
        _status["state"] = "running"
        agent = HospitalRagAgent(llm)
        gateway = _WarmupGateway(mcp, session_id="warmup", conversation_id="warmup")
        failed = []
        for q in questions:
            if not await _answer(agent, gateway, q):
                failed.append(q)
            _status["done"] += 1
        for q in failed:  # e.g. the model was still loading or the search index was being built
            if await _answer(agent, gateway, q):
                failed.remove(q)
        _status.update(state="done", cached=len(questions) - len(failed), seconds=round(time.perf_counter() - started, 1))
        log.info("Answer warm-up finished: %d/%d answers cached in %.1fs", _status["cached"], len(questions),
                 _status["seconds"])
        while keep_warm_seconds > 0:  # renew keep_alive so the first question after a quiet period stays fast
            await asyncio.sleep(keep_warm_seconds)
            await llm.warm()
    except asyncio.CancelledError:
        if _status["state"] != "done":
            _status["state"] = "cancelled"
        raise

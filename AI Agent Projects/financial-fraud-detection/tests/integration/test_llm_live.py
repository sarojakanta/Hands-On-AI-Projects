"""Live checks against a real local Ollama. Skipped unless RUN_LIVE_LLM=1.

    $env:RUN_LIVE_LLM="1"; .\\.venv\\Scripts\\python -m pytest -m live
"""

from __future__ import annotations

import os
from typing import Literal

import pytest
from pydantic import BaseModel

from llm.manager import LLMManager, ProviderRuntime, RuntimeConfig, ScopeConfig, Target
from llm.types import ChatMessage, LLMRequest

pytestmark = [pytest.mark.live,
              pytest.mark.skipif(os.environ.get("RUN_LIVE_LLM") != "1", reason="set RUN_LIVE_LLM=1 to run")]

URL = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434")
MODEL = os.environ.get("LIVE_OLLAMA_MODEL", "llama3.1:latest")


@pytest.fixture(scope="module")
def manager() -> LLMManager:
    ollama = ProviderRuntime("ollama", "ollama", URL, None, True, True, False, MODEL, 240, 1, "json_schema", False)
    cfg = RuntimeConfig(providers={"ollama": ollama},
                        scopes={"default": ScopeConfig("default", (Target("ollama", MODEL),), max_tokens=200)})
    return LLMManager(lambda: cfg)


class Assessment(BaseModel):
    risk: Literal["LOW", "MEDIUM", "HIGH"]
    reasons: list[str]


def test_live_text(manager: LLMManager) -> None:
    r = manager.complete(LLMRequest(messages=(ChatMessage("user", "Reply with the single word OK."),), max_tokens=5))
    assert r.response.provider == "ollama" and "ok" in r.response.text.lower() and not r.response.is_mock
    assert r.response.input_tokens and r.response.output_tokens


def test_live_structured(manager: LLMManager) -> None:
    verdict, result = manager.structured(LLMRequest(
        messages=(ChatMessage("user", "A customer sends 30x their usual amount to a payee added 2 minutes ago, "
                                      "right after 4 failed logins from a new device. Assess the risk."),),
        system="You are a fraud analyst assistant. Be concise."), Assessment)
    assert verdict.risk in {"MEDIUM", "HIGH"} and verdict.reasons
    assert result.attempts[-1].status == "SUCCESS"


def test_live_model_listing(manager: LLMManager) -> None:
    assert MODEL in manager.provider("ollama").list_models()


def test_live_ollama_embeddings_rank_related_text_first() -> None:
    from rag.embeddings import OllamaEmbedder

    model = os.environ.get("LIVE_EMBED_MODEL", "qwen3-embedding:0.6b")
    query, related, unrelated = OllamaEmbedder(URL, model).embed(
        ["money forwarded to a shared collector account", "mule accounts send funds onward to one collector",
         "branch opening hours during public holidays"])
    dot = lambda a, b: sum(x * y for x, y in zip(a, b, strict=True))  # noqa: E731
    assert dot(query, related) > dot(query, unrelated) + 0.1

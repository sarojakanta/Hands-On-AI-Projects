"""Adapter tests against recorded-shape HTTP responses (no network, no cost)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from llm.providers import AnthropicProvider, MockProvider, OllamaProvider, OpenAICompatibleProvider, ProviderSettings
from llm.providers.base import extract_json_text
from llm.providers.mock import example_from_schema
from llm.types import (
    ChatMessage,
    LLMAuthError,
    LLMBadRequestError,
    LLMBadResponseError,
    LLMRateLimitError,
    LLMRequest,
    LLMTimeoutError,
    LLMUnavailableError,
)

KEY = "sk-test-SECRET-0123456789abcdef"
REQ = LLMRequest(messages=(ChatMessage("user", "hello"),), system="be brief", max_tokens=50)
SCHEMA = {"type": "object", "properties": {"risk": {"type": "string", "enum": ["LOW", "HIGH"]}}, "required": ["risk"]}


class Recorder:
    def __init__(self, status: int = 200, body: Any = None, headers: dict[str, str] | None = None,
                 exc: Exception | None = None) -> None:
        self.status, self.body, self.headers, self.exc = status, body, headers or {}, exc
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.exc:
            raise self.exc
        return httpx.Response(self.status, json=self.body, headers=self.headers)

    @property
    def last(self) -> dict[str, Any]:
        return json.loads(self.requests[-1].content)


def make(cls, rec: Recorder, *, key: str | None = KEY, mode: str = "json_object", local: bool = False):  # type: ignore[no-untyped-def]
    settings = ProviderSettings("p", "x", "https://api.test/v1", SecretStr(key) if key else None, 10, mode, local)
    return cls(settings, httpx.MockTransport(rec))


OPENAI_OK = {"model": "gpt-x", "choices": [{"message": {"content": '{"risk":"HIGH"}'}, "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 12, "completion_tokens": 3}}


def test_openai_compatible_request_and_usage() -> None:
    rec = Recorder(body=OPENAI_OK)
    r = make(OpenAICompatibleProvider, rec).chat(REQ, "gpt-x")
    req = rec.requests[0]
    assert req.url.path == "/v1/chat/completions" and req.headers["authorization"] == f"Bearer {KEY}"
    assert rec.last["messages"][0] == {"role": "system", "content": "be brief"} and rec.last["max_tokens"] == 50
    assert (r.text, r.input_tokens, r.output_tokens, r.finish_reason) == ('{"risk":"HIGH"}', 12, 3, "stop")


@pytest.mark.parametrize(("mode", "expected"), [("json_schema", "json_schema"), ("json_object", "json_object"),
                                                ("prompt", None)])
def test_openai_structured_modes(mode: str, expected: str | None) -> None:
    rec = Recorder(body=OPENAI_OK)
    make(OpenAICompatibleProvider, rec, mode=mode).chat(LLMRequest(messages=REQ.messages, json_schema=SCHEMA), "m")
    fmt = rec.last.get("response_format")
    assert (fmt or {}).get("type") == expected
    if mode != "json_schema":
        assert "JSON Schema" in rec.last["messages"][0]["content"]


def test_ollama_request_uses_native_schema_and_maps_usage() -> None:
    rec = Recorder(body={"model": "llama3.1:latest", "message": {"content": '{"risk":"LOW"}'}, "done_reason": "stop",
                         "prompt_eval_count": 20, "eval_count": 4})
    r = make(OllamaProvider, rec, key=None, local=True).chat(LLMRequest(messages=REQ.messages, json_schema=SCHEMA),
                                                             "llama3.1:latest")
    assert rec.requests[0].url.path == "/v1/api/chat" or rec.requests[0].url.path.endswith("/api/chat")
    assert rec.last["format"] == SCHEMA and rec.last["stream"] is False and rec.last["options"]["temperature"] == 0
    assert rec.last["think"] is False
    assert "authorization" not in rec.requests[0].headers
    assert (r.input_tokens, r.output_tokens, r.model) == (20, 4, "llama3.1:latest")
    assert "num_ctx" not in rec.last["options"]  # unknown window: leave the server default


def test_ollama_sends_configured_context_window() -> None:
    rec = Recorder(body={"model": "m", "message": {"content": "ok"}, "done_reason": "stop"})
    settings = ProviderSettings("p", "ollama", "http://localhost:11434", None, 10, "json_schema", True, 4096)
    OllamaProvider(settings, httpx.MockTransport(rec)).chat(REQ, "m")
    assert rec.last["options"]["num_ctx"] == 4096 and rec.last["options"]["num_predict"] == 50


def test_anthropic_request_shape() -> None:
    rec = Recorder(body={"model": "claude-x", "content": [{"type": "text", "text": "hi"}],
                         "stop_reason": "end_turn", "usage": {"input_tokens": 9, "output_tokens": 1}})
    r = make(AnthropicProvider, rec).chat(REQ, "claude-x")
    req = rec.requests[0]
    assert req.url.path.endswith("/v1/messages") and req.headers["x-api-key"] == KEY
    assert req.headers["anthropic-version"] and rec.last["system"] == "be brief"
    assert all(m["role"] != "system" for m in rec.last["messages"])
    assert (r.text, r.input_tokens, r.output_tokens) == ("hi", 9, 1)


@pytest.mark.parametrize(
    ("status", "headers", "error"),
    [(401, {}, LLMAuthError), (403, {}, LLMAuthError), (429, {"retry-after": "7"}, LLMRateLimitError),
     (500, {}, LLMUnavailableError), (503, {}, LLMUnavailableError), (504, {}, LLMTimeoutError),
     (400, {}, LLMBadRequestError), (404, {}, LLMBadRequestError)],
)
def test_http_errors_map_to_common_types(status: int, headers: dict[str, str], error: type) -> None:
    rec = Recorder(status, {"error": {"message": f"echo of key {KEY}"}}, headers)
    with pytest.raises(error) as exc:
        make(OpenAICompatibleProvider, rec).chat(REQ, "m")
    assert KEY not in str(exc.value)  # provider error bodies never leak the key
    if status == 429:
        assert exc.value.retry_after == 7.0
    assert exc.value.retryable == (status in (429, 500, 503, 504))


def test_network_errors_map_to_retryable_types() -> None:
    req = httpx.Request("POST", "https://api.test")
    with pytest.raises(LLMTimeoutError):
        make(OpenAICompatibleProvider, Recorder(exc=httpx.ReadTimeout("slow", request=req))).chat(REQ, "m")
    with pytest.raises(LLMUnavailableError):
        make(OpenAICompatibleProvider, Recorder(exc=httpx.ConnectError("refused", request=req))).chat(REQ, "m")


def test_missing_key_fails_before_any_request() -> None:
    rec = Recorder(body=OPENAI_OK)
    with pytest.raises(LLMAuthError):
        make(AnthropicProvider, rec, key=None).chat(REQ, "m")
    with pytest.raises(LLMAuthError):
        make(OpenAICompatibleProvider, rec, key=None).chat(REQ, "m")
    assert rec.requests == []


def test_local_openai_compatible_server_needs_no_key() -> None:
    rec = Recorder(body=OPENAI_OK)
    make(OpenAICompatibleProvider, rec, key=None, local=True).chat(REQ, "m")
    assert "authorization" not in rec.requests[0].headers


def test_unexpected_body_is_bad_response() -> None:
    with pytest.raises(LLMBadResponseError):
        make(OpenAICompatibleProvider, Recorder(body={"choices": []})).chat(REQ, "m")


def test_list_models() -> None:
    assert make(OpenAICompatibleProvider, Recorder(body={"data": [{"id": "b"}, {"id": "a"}]})).list_models() == ["a", "b"]
    assert make(OllamaProvider, Recorder(body={"models": [{"name": "llama3.1:latest"}]}), key=None,
                local=True).list_models() == ["llama3.1:latest"]


# ------------------------------------------------------------------ mock
def test_mock_produces_schema_valid_json_and_is_marked() -> None:
    from pydantic import BaseModel, Field

    class Finding(BaseModel):
        title: str = Field(min_length=6)
        score: float = Field(ge=0, le=100)
        tags: list[str]
        severity: str | None = None

    mock = MockProvider(ProviderSettings("mock", "mock", ""))
    r = mock.chat(LLMRequest(messages=REQ.messages, json_schema=Finding.model_json_schema()), "mock-llm")
    assert r.is_mock and Finding.model_validate_json(r.text)
    assert mock.chat(REQ, "mock-echo").text == "hello"
    with pytest.raises(LLMTimeoutError):
        mock.chat(REQ, "mock-timeout")


def test_extract_json_text_handles_fences_and_prose() -> None:
    assert extract_json_text('Sure!\n```json\n{"a": 1}\n```') == '{"a": 1}'
    assert extract_json_text('Result: {"a": {"b": 2}} done') == '{"a": {"b": 2}}'
    with pytest.raises(LLMBadResponseError):
        extract_json_text("no json here")


def test_example_from_schema_handles_refs_and_enums() -> None:
    schema = {"$defs": {"Level": {"enum": ["LOW", "HIGH"]}},
              "properties": {"level": {"$ref": "#/$defs/Level"}, "n": {"type": "integer", "minimum": 3}},
              "required": ["level", "n"], "type": "object"}
    assert example_from_schema(schema) == {"level": "LOW", "n": 3}


def test_reasoning_blocks_are_stripped_before_json_extraction() -> None:
    from llm.providers.base import strip_reasoning

    raw = '<think>The user wants {risk}. Let me think about {"a": 1}...</think>\n{"risk": "HIGH"}'
    assert strip_reasoning(raw) == '{"risk": "HIGH"}'
    assert extract_json_text(strip_reasoning(raw)) == '{"risk": "HIGH"}'
    assert strip_reasoning("<THINKING>x</THINKING>answer") == "answer"
    assert strip_reasoning("<think>cut off by max_tokens") == ""
    assert strip_reasoning("plain answer") == "plain answer"


def test_cloud_model_names_are_configurable_and_claude_retries_without_temperature() -> None:
    from app.config import get_settings
    from llm.registry import builtin_providers
    from services.llm_service import cloud_models

    settings = get_settings().model_copy(update={"anthropic_default_model": "claude-new", "groq_default_model": "g-new",
                                                 "openai_default_model": "o-new",
                                                 "openrouter_default_model": "r/new"})
    seeded = {b.name: b.default_model for b in builtin_providers("http://localhost:11434", "llama", cloud_models(settings))}
    assert seeded == {"ollama": "llama", "openai": "o-new", "anthropic": "claude-new", "groq": "g-new",
                      "openrouter": "r/new", "mock": "mock-llm"}

    # Newer Claude models answer 400 to `temperature`: retry once without it, then skip it for that model.
    calls: list[dict[str, Any]] = []

    def claude(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body)
        if "temperature" in body:
            return httpx.Response(400, json={"type": "error", "error": {
                "type": "invalid_request_error", "message": "`temperature` is deprecated for this model."}})
        return httpx.Response(200, json={"model": body["model"], "content": [{"type": "text", "text": "OK"}],
                                         "stop_reason": "end_turn", "usage": {"input_tokens": 3, "output_tokens": 1}})

    provider = AnthropicProvider(ProviderSettings("anthropic", "anthropic", "https://api.test", SecretStr(KEY), 10,
                                                  "prompt", False), httpx.MockTransport(claude))
    assert provider.chat(REQ, "claude-test-no-temp").text == "OK"
    assert provider.chat(REQ, "claude-test-no-temp").text == "OK"
    assert ["temperature" in c for c in calls] == [True, False, False]

"""Concrete LLM providers implemented over plain HTTPS (httpx).

Adding a provider = one subclass + one entry in ``PROVIDER_REGISTRY``.
OpenAI, Groq and OpenRouter share the OpenAI-compatible chat-completions protocol.
"""
import json
import uuid

import httpx

from app.core.logging import get_logger
from app.integrations.llm.base import (
    LLMError, LLMMessage, LLMNotConfigured, LLMProvider, LLMResponse, ToolCall, ToolSpec,
)

log = get_logger(__name__)


def _call_id() -> str:
    return "call_" + uuid.uuid4().hex[:12]


def _args(raw) -> dict:
    """Tool-call arguments as a dict (providers send a dict or a JSON string)."""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            value = json.loads(raw)
        except ValueError as exc:
            raise LLMError("tool call arguments are not valid JSON") from exc
        return value if isinstance(value, dict) else {}
    return {}


def _function(t: ToolSpec) -> dict:
    return {"type": "function", "function": {"name": t.name, "description": t.description, "parameters": t.parameters}}

class _HttpProvider(LLMProvider):
    def __init__(self, model: str, timeout: float, temperature: float, *, base_url: str = "", api_key: str = "",
                 transport: httpx.AsyncBaseTransport | None = None):
        super().__init__(model, timeout, temperature)
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._transport = transport

    async def _post(self, path: str, payload: dict, headers: dict, timeout: float | None = None) -> dict:
        try:
            async with httpx.AsyncClient(timeout=timeout or self.timeout, transport=self._transport) as client:
                resp = await client.post(self.base_url + path, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            raise LLMError(f"{self.name}: connection failed ({type(exc).__name__})") from exc
        if resp.status_code >= 400:
            # Never echo the body: it may contain request fragments.
            raise LLMError(f"{self.name}: HTTP {resp.status_code}")
        try:
            return resp.json()
        except ValueError as exc:
            raise LLMError(f"{self.name}: invalid JSON response") from exc


class OpenAICompatibleProvider(_HttpProvider):
    """OpenAI, Groq, OpenRouter (``/chat/completions``)."""

    name = "openai"
    requires_key = True

    async def complete(self, messages, json_mode=False, max_tokens=600) -> LLMResponse:
        if self.requires_key and not self._api_key:
            raise LLMNotConfigured(f"{self.name}: API key not configured")
        payload: dict = {
            "model": self.model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "temperature": self.temperature,
            "max_tokens": max_tokens,
        }
        if json_mode and self.name in ("openai", "groq"):
            payload["response_format"] = {"type": "json_object"}
        headers = {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}
        data = await self._post("/chat/completions", payload, headers)
        try:
            text = data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"{self.name}: unexpected response shape") from exc
        return LLMResponse(text=text, provider=self.name, model=self.model, usage=data.get("usage", {}))

    supports_tools = True

    @staticmethod
    def _wire(m: LLMMessage) -> dict:
        if m.role == "tool":
            return {"role": "tool", "tool_call_id": m.tool_call_id, "content": m.content}
        msg: dict = {"role": m.role, "content": m.content}
        if m.tool_calls:
            msg["tool_calls"] = [{"id": c.id, "type": "function",
                                  "function": {"name": c.name, "arguments": json.dumps(c.arguments)}}
                                 for c in m.tool_calls]
        return msg

    async def complete_tools(self, messages, tools, max_tokens=600, timeout=None) -> LLMResponse:
        if self.requires_key and not self._api_key:
            raise LLMNotConfigured(f"{self.name}: API key not configured")
        payload = {"model": self.model, "messages": [self._wire(m) for m in messages],
                   "temperature": self.temperature, "max_tokens": max_tokens,
                   "tools": [_function(t) for t in tools], "tool_choice": "auto"}
        headers = {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}
        data = await self._post("/chat/completions", payload, headers, timeout)
        try:
            msg = data["choices"][0]["message"]
            calls = [ToolCall(c.get("id") or _call_id(), c["function"]["name"], _args(c["function"].get("arguments")))
                     for c in msg.get("tool_calls") or []]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"{self.name}: unexpected response shape") from exc
        return LLMResponse(text=msg.get("content") or "", provider=self.name, model=self.model,
                           usage=data.get("usage", {}), tool_calls=calls)


class GroqProvider(OpenAICompatibleProvider):
    name = "groq"


class OpenRouterProvider(OpenAICompatibleProvider):
    name = "openrouter"


class OllamaProvider(_HttpProvider):
    """Local Ollama server (``/api/chat``). Prompts stay on the machine."""

    name = "ollama"
    external = False
    keep_alive = "30m"  # how long Ollama keeps the model in memory after a request

    supports_tools = True
    THINKING_MODELS = ("qwen3", "deepseek-r1")  # "thinking" models: disabled for speed (think=false)

    def _base_payload(self, messages: list[LLMMessage], max_tokens: int) -> dict:
        payload: dict = {
            "model": self.model,
            "messages": [self._wire(m) for m in messages],
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": {"temperature": self.temperature, "num_predict": max_tokens},
        }
        if self.model.startswith(self.THINKING_MODELS):
            payload["think"] = False
        return payload

    @staticmethod
    def _wire(m: LLMMessage) -> dict:
        msg: dict = {"role": m.role, "content": m.content}
        if m.role == "tool" and m.name:
            msg["tool_name"] = m.name
        if m.tool_calls:
            msg["tool_calls"] = [{"function": {"name": c.name, "arguments": c.arguments}} for c in m.tool_calls]
        return msg

    async def complete_tools(self, messages, tools, max_tokens=600, timeout=None) -> LLMResponse:
        payload = self._base_payload(messages, max_tokens)
        payload["tools"] = [_function(t) for t in tools]
        data = await self._post("/api/chat", payload, {"Content-Type": "application/json"}, timeout)
        try:
            msg = data["message"]
            calls = [ToolCall(_call_id(), c["function"]["name"], _args(c["function"].get("arguments")))
                     for c in msg.get("tool_calls") or []]
        except (KeyError, TypeError) as exc:
            raise LLMError("ollama: unexpected response shape") from exc
        usage = {"prompt_tokens": data.get("prompt_eval_count"), "completion_tokens": data.get("eval_count")}
        return LLMResponse(text=msg.get("content") or "", provider=self.name, model=self.model, usage=usage,
                           tool_calls=calls)

    async def complete(self, messages, json_mode=False, max_tokens=600) -> LLMResponse:
        payload = self._base_payload(messages, max_tokens)
        if json_mode:
            payload["format"] = "json"
        data = await self._post("/api/chat", payload, {"Content-Type": "application/json"})
        try:
            text = data["message"]["content"]
        except (KeyError, TypeError) as exc:
            raise LLMError("ollama: unexpected response shape") from exc
        usage = {"prompt_tokens": data.get("prompt_eval_count"), "completion_tokens": data.get("eval_count")}
        return LLMResponse(text=text, provider=self.name, model=self.model, usage=usage)

    async def warm(self, timeout: float = 180.0) -> bool:
        """Load the model into memory (a generate request without a prompt) and renew ``keep_alive``.

        Loading a model from disk can take longer than the normal request timeout, so this uses its own.
        """
        try:
            async with httpx.AsyncClient(timeout=timeout, transport=self._transport) as client:
                resp = await client.post(self.base_url + "/api/generate",
                                         json={"model": self.model, "keep_alive": self.keep_alive})
            return resp.status_code < 400
        except httpx.HTTPError as exc:
            log.warning("ollama: model warm-up failed (%s)", type(exc).__name__)
            return False


class AnthropicProvider(_HttpProvider):
    """Anthropic Claude (``/v1/messages``)."""

    name = "anthropic"

    async def complete(self, messages, json_mode=False, max_tokens=600) -> LLMResponse:
        if not self._api_key:
            raise LLMNotConfigured("anthropic: API key not configured")
        system = "\n\n".join(m.content for m in messages if m.role == "system")
        if json_mode:
            system += "\n\nRespond with a single valid JSON object and nothing else."
        payload = {
            "model": self.model,
            "max_tokens": max_tokens,
            "temperature": self.temperature,
            "messages": [{"role": m.role, "content": m.content} for m in messages if m.role != "system"],
        }
        if system.strip():
            payload["system"] = system.strip()
        headers = {"x-api-key": self._api_key, "anthropic-version": "2023-06-01", "Content-Type": "application/json"}
        data = await self._post("/v1/messages", payload, headers)
        try:
            text = "".join(block.get("text", "") for block in data["content"] if block.get("type") == "text")
        except (KeyError, TypeError) as exc:
            raise LLMError("anthropic: unexpected response shape") from exc
        return LLMResponse(text=text, provider=self.name, model=self.model, usage=data.get("usage", {}))

    supports_tools = True

    @staticmethod
    def _wire_messages(messages: list[LLMMessage]) -> list[dict]:
        """Anthropic format: tool calls are ``tool_use`` blocks, results are ``tool_result`` blocks in a user turn."""
        out: list[dict] = []
        for m in messages:
            if m.role == "system":
                continue
            if m.role == "tool":
                block = {"type": "tool_result", "tool_use_id": m.tool_call_id, "content": m.content}
                if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list):
                    out[-1]["content"].append(block)  # results of parallel calls share one user turn
                else:
                    out.append({"role": "user", "content": [block]})
                continue
            if m.role == "assistant" and m.tool_calls:
                blocks = ([{"type": "text", "text": m.content}] if m.content else []) + [
                    {"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments} for c in m.tool_calls]
                out.append({"role": "assistant", "content": blocks})
                continue
            out.append({"role": m.role, "content": m.content})
        return out

    async def complete_tools(self, messages, tools, max_tokens=600, timeout=None) -> LLMResponse:
        if not self._api_key:
            raise LLMNotConfigured("anthropic: API key not configured")
        system = "\n\n".join(m.content for m in messages if m.role == "system").strip()
        payload = {"model": self.model, "max_tokens": max_tokens, "temperature": self.temperature,
                   "messages": self._wire_messages(messages),
                   "tools": [{"name": t.name, "description": t.description, "input_schema": t.parameters}
                             for t in tools]}
        if system:
            payload["system"] = system
        headers = {"x-api-key": self._api_key, "anthropic-version": "2023-06-01", "Content-Type": "application/json"}
        data = await self._post("/v1/messages", payload, headers, timeout)
        try:
            blocks = data["content"]
            text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
            calls = [ToolCall(b.get("id") or _call_id(), b["name"], _args(b.get("input")))
                     for b in blocks if b.get("type") == "tool_use"]
        except (KeyError, TypeError) as exc:
            raise LLMError("anthropic: unexpected response shape") from exc
        return LLMResponse(text=text, provider=self.name, model=self.model, usage=data.get("usage", {}),
                           tool_calls=calls)


class MockProvider(LLMProvider):
    """Deterministic offline provider. Used by default and in every test.

    It never invents content: for JSON requests it returns an ``unknown`` intent
    so the rule-based router stays in charge, and for free text it returns nothing,
    which makes agents fall back to extractive, source-grounded answers.
    """

    name = "mock"
    external = False

    def __init__(self, model: str = "mock-deterministic", timeout: float = 1, temperature: float = 0,
                 scripted: list[str] | None = None, tool_script: list | None = None):
        super().__init__(model, timeout, temperature)
        self.scripted = list(scripted or [])
        self.calls: list[list[LLMMessage]] = []
        # Scripted agent behaviour for tests: each step is a final text (str) or a list of tool calls given as
        # (name, arguments) pairs. Without a script the mock offers no tool calling, so agents stay deterministic.
        self.tool_script = list(tool_script) if tool_script is not None else None
        self.supports_tools = tool_script is not None
        self.tool_calls_seen: list[list[LLMMessage]] = []

    async def complete_tools(self, messages, tools, max_tokens=600, timeout=None) -> LLMResponse:
        if self.tool_script is None:
            raise LLMNotConfigured("mock: no tool script")
        self.tool_calls_seen.append(list(messages))
        step = self.tool_script.pop(0) if self.tool_script else ""
        if isinstance(step, str):
            return LLMResponse(text=step, provider=self.name, model=self.model)
        calls = [ToolCall(_call_id(), name, dict(args)) for name, args in step]
        return LLMResponse(text="", provider=self.name, model=self.model, tool_calls=calls)

    async def complete(self, messages, json_mode=False, max_tokens=600) -> LLMResponse:
        self.calls.append(list(messages))
        if self.scripted:
            text = self.scripted.pop(0)
        elif json_mode:
            text = json.dumps({"intent": "unknown", "confidence": 0.0})
        else:
            text = ""
        return LLMResponse(text=text, provider=self.name, model=self.model)


PROVIDER_REGISTRY: dict[str, type[LLMProvider]] = {
    "ollama": OllamaProvider,
    "openai": OpenAICompatibleProvider,
    "anthropic": AnthropicProvider,
    "groq": GroqProvider,
    "openrouter": OpenRouterProvider,
    "mock": MockProvider,
}

DEFAULT_BASE_URLS = {
    "openai": "https://api.openai.com/v1",
    "groq": "https://api.groq.com/openai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "anthropic": "https://api.anthropic.com",
}

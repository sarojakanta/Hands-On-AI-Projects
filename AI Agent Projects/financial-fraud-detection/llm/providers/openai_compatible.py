"""OpenAI Chat Completions API and every service that implements it.

Covers OpenAI, Groq, OpenRouter, Together, Mistral, DeepSeek, vLLM, LM Studio and similar:
only ``base_url``, the API key and the structured-output mode differ.
"""

from __future__ import annotations

from typing import Any

from llm.providers.base import BaseProvider, raise_unexpected, schema_instruction
from llm.types import LLMRequest, LLMResponse


class OpenAICompatibleProvider(BaseProvider):
    def _auth_headers(self) -> dict[str, str]:
        key = self.settings.api_key
        if key is None and not self.settings.is_local:
            key = self._require_key()
        return {"Authorization": f"Bearer {key.get_secret_value()}"} if key else {}

    def chat(self, request: LLMRequest, model: str) -> LLMResponse:
        system = request.system
        mode = self.settings.structured_output
        if request.json_schema is not None and mode != "json_schema":
            system = f"{system}\n\n{schema_instruction(request)}".strip()
        messages: list[dict[str, str]] = [{"role": "system", "content": system}] if system else []
        messages += [{"role": m.role, "content": m.content} for m in request.messages]
        payload: dict[str, Any] = {"model": model, "messages": messages, "temperature": request.temperature,
                                   "max_tokens": request.max_tokens}
        if request.json_schema is not None:
            if mode == "json_schema":
                payload["response_format"] = {"type": "json_schema", "json_schema": {
                    "name": request.schema_name, "schema": request.json_schema, "strict": False}}
            elif mode == "json_object":
                payload["response_format"] = {"type": "json_object"}
        body, latency = self._post("/chat/completions", payload, self._auth_headers())
        try:
            choice = body["choices"][0]
            text = choice["message"]["content"] or ""
        except (KeyError, IndexError, TypeError) as exc:
            raise raise_unexpected(self.name, exc) from exc
        usage = body.get("usage") or {}
        return LLMResponse(text=text, provider=self.name, model=body.get("model", model),
                           input_tokens=usage.get("prompt_tokens"), output_tokens=usage.get("completion_tokens"),
                           latency_ms=latency, finish_reason=choice.get("finish_reason"))

    def list_models(self) -> list[str]:
        return sorted(m["id"] for m in self._get("/models", self._auth_headers()).get("data", []))

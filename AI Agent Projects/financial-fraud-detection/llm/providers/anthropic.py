"""Anthropic Messages API (Claude)."""

from __future__ import annotations

from typing import Any

import threading

from llm.providers.base import BaseProvider, raise_unexpected, schema_instruction
from llm.types import LLMBadRequestError, LLMRequest, LLMResponse

API_VERSION = "2023-06-01"
# Newer Claude models reject `temperature` (400 "temperature is deprecated for this model"). Such
# models are remembered per process, so only the first call pays for the extra round trip.
_NO_TEMPERATURE: set[str] = set()
_LOCK = threading.Lock()


class AnthropicProvider(BaseProvider):
    def _auth_headers(self) -> dict[str, str]:
        return {"x-api-key": self._require_key().get_secret_value(), "anthropic-version": API_VERSION}

    def chat(self, request: LLMRequest, model: str) -> LLMResponse:
        system = request.system
        if request.json_schema is not None:
            system = f"{system}\n\n{schema_instruction(request)}".strip()
        # Anthropic requires alternating user/assistant turns; system goes in its own field.
        messages = [{"role": m.role, "content": m.content} for m in request.messages if m.role != "system"]
        payload: dict[str, Any] = {"model": model, "max_tokens": request.max_tokens, "messages": messages}
        if model not in _NO_TEMPERATURE:
            payload["temperature"] = request.temperature
        if system:
            payload["system"] = system
        try:
            body, latency = self._post("/v1/messages", payload, self._auth_headers())
        except LLMBadRequestError as exc:
            if "temperature" not in payload or "temperature" not in str(exc).lower():
                raise
            with _LOCK:
                _NO_TEMPERATURE.add(model)
            payload.pop("temperature")
            body, latency = self._post("/v1/messages", payload, self._auth_headers())
        try:
            text = "".join(block.get("text", "") for block in body["content"] if block.get("type") == "text")
        except (KeyError, TypeError) as exc:
            raise raise_unexpected(self.name, exc) from exc
        usage = body.get("usage") or {}
        return LLMResponse(text=text, provider=self.name, model=body.get("model", model),
                           input_tokens=usage.get("input_tokens"), output_tokens=usage.get("output_tokens"),
                           latency_ms=latency, finish_reason=body.get("stop_reason"))

    def list_models(self) -> list[str]:
        return sorted(m["id"] for m in self._get("/v1/models", self._auth_headers()).get("data", []))

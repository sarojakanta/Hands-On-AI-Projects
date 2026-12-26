"""Ollama (local). Uses /api/chat with native JSON-schema structured output (``format``)."""

from __future__ import annotations

from typing import Any

from llm.providers.base import BaseProvider, raise_unexpected
from llm.types import LLMRequest, LLMResponse


class OllamaProvider(BaseProvider):
    def chat(self, request: LLMRequest, model: str) -> LLMResponse:
        messages: list[dict[str, str]] = []
        if request.system:
            messages.append({"role": "system", "content": request.system})
        messages += [{"role": m.role, "content": m.content} for m in request.messages]
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
            "options": {"temperature": request.temperature, "num_predict": request.max_tokens,
                        # Explicit, so the manager's budget check matches what the server uses. Keep it equal to
                        # other apps' setting where possible: a different num_ctx makes Ollama reload the model.
                        **({"num_ctx": self.settings.context_window} if self.settings.context_window else {})},
            "keep_alive": "10m",  # keep the model loaded between agent calls
            # Reasoning models (qwen3, deepseek-r1) otherwise spend the whole token budget on hidden
            # "thinking" and return empty content. Ignored by models without thinking support.
            "think": False,
        }
        if request.json_schema is not None:
            payload["format"] = request.json_schema
        body, latency = self._post("/api/chat", payload, self._auth_headers())
        try:
            text = body["message"]["content"]
        except (KeyError, TypeError) as exc:
            raise raise_unexpected(self.name, exc) from exc
        return LLMResponse(text=text, provider=self.name, model=body.get("model", model),
                           input_tokens=body.get("prompt_eval_count"), output_tokens=body.get("eval_count"),
                           latency_ms=latency, finish_reason=body.get("done_reason"))

    def list_models(self) -> list[str]:
        return sorted(m["name"] for m in self._get("/api/tags", self._auth_headers()).get("models", []))

    def _auth_headers(self) -> dict[str, str]:
        # Optional: Ollama behind an authenticating proxy.
        key = self.settings.api_key
        return {"Authorization": f"Bearer {key.get_secret_value()}"} if key else {}

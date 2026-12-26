"""Deterministic offline provider for tests, demos and as a last-resort fallback.

Responses are always marked ``is_mock=True`` so nothing downstream can mistake them for a
real model's analysis.

Models:
- ``mock-llm``: fixed text, or a minimal schema-valid JSON object when a schema is requested.
- ``mock-echo``: returns the last user message verbatim (lets tests see what was sent).
- ``mock-timeout`` / ``mock-unavailable`` / ``mock-ratelimit`` / ``mock-auth`` / ``mock-badjson``:
  raise the matching error, for exercising retries and fallbacks.
"""

from __future__ import annotations

import json
from typing import Any

from llm.providers.base import BaseProvider
from llm.types import (
    LLMAuthError,
    LLMRateLimitError,
    LLMRequest,
    LLMResponse,
    LLMTimeoutError,
    LLMUnavailableError,
)

MOCK_MODELS = ("mock-llm", "mock-echo", "mock-timeout", "mock-unavailable", "mock-ratelimit", "mock-auth",
               "mock-badjson")
MOCK_TEXT = "[MOCK LLM RESPONSE] No real model was called. Configure a real provider for analysis."


def example_from_schema(schema: dict[str, Any], defs: dict[str, Any] | None = None) -> Any:
    """Smallest value that satisfies a (Pydantic-generated) JSON Schema."""
    defs = defs if defs is not None else schema.get("$defs", {})
    if "$ref" in schema:
        return example_from_schema(defs[schema["$ref"].split("/")[-1]], defs)
    for key in ("anyOf", "oneOf", "allOf"):
        if key in schema:
            options = [s for s in schema[key] if s.get("type") != "null"] or schema[key]
            return example_from_schema(options[0], defs)
    if "enum" in schema:
        return schema["enum"][0]
    if "const" in schema:
        return schema["const"]
    if "default" in schema:
        return schema["default"]
    kind = schema.get("type")
    if kind == "object" or "properties" in schema:
        props = schema.get("properties", {})
        return {k: example_from_schema(v, defs) for k, v in props.items() if k in schema.get("required", props)}
    if kind == "array":
        minimum = schema.get("minItems", 0)
        return [example_from_schema(schema.get("items", {}), defs) for _ in range(minimum)]
    if kind == "string":
        text = "mock".ljust(schema.get("minLength", 0), "x")
        return text[: schema["maxLength"]] if "maxLength" in schema else text
    if kind == "integer":
        return int(schema.get("minimum", 0))
    if kind == "number":
        return float(schema.get("minimum", 0))
    if kind == "boolean":
        return False
    return None


class MockProvider(BaseProvider):
    def chat(self, request: LLMRequest, model: str) -> LLMResponse:
        failures = {"mock-timeout": LLMTimeoutError, "mock-unavailable": LLMUnavailableError,
                    "mock-ratelimit": LLMRateLimitError, "mock-auth": LLMAuthError}
        if model in failures:
            raise failures[model](f"{self.name}: simulated {model[5:]}")
        if model == "mock-echo":
            text = next((m.content for m in reversed(request.messages) if m.role == "user"), "")
        elif model == "mock-badjson":
            text = "this is not json"
        elif request.json_schema is not None:
            text = json.dumps(example_from_schema(request.json_schema))
        else:
            text = MOCK_TEXT
        words = sum(len(m.content.split()) for m in request.messages) + len(request.system.split())
        return LLMResponse(text=text, provider=self.name, model=model, input_tokens=words,
                           output_tokens=len(text.split()), latency_ms=0, finish_reason="stop", is_mock=True)

    def list_models(self) -> list[str]:
        return list(MOCK_MODELS)

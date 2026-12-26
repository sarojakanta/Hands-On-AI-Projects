"""Provider adapter contract and shared HTTP error mapping."""

from __future__ import annotations

import json
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

import httpx
from pydantic import SecretStr

from llm.types import (
    LLMAuthError,
    LLMBadRequestError,
    LLMBadResponseError,
    LLMError,
    LLMRateLimitError,
    LLMRequest,
    LLMResponse,
    LLMTimeoutError,
    LLMUnavailableError,
)


@dataclass(frozen=True)
class ProviderSettings:
    name: str
    kind: str
    base_url: str
    api_key: SecretStr | None = None
    timeout_seconds: float = 60.0
    structured_output: str = "json_object"  # json_schema | json_object | prompt
    is_local: bool = False
    context_window: int | None = None


def schema_instruction(request: LLMRequest) -> str:
    """Prompt-level fallback for providers without native schema enforcement."""
    if request.json_schema is None:
        return ""
    return ("Respond with a single JSON object only, no prose and no code fences. It must validate "
            f"against this JSON Schema:\n{json.dumps(request.json_schema, separators=(',', ':'))}")


_THINK_BLOCK = re.compile(r"<(think|thinking|reasoning)>.*?</\1>\s*", re.S | re.I)


def strip_reasoning(text: str) -> str:
    """Remove chain-of-thought blocks emitted by reasoning models (qwen3, deepseek-r1, ...)."""
    stripped = _THINK_BLOCK.sub("", text)
    # An unterminated block (output cut off by max_tokens) leaves no usable answer after it.
    return re.sub(r"<(think|thinking|reasoning)>.*\Z", "", stripped, flags=re.S | re.I).strip()


def extract_json_text(text: str) -> str:
    """Strip code fences / leading prose and return the outermost JSON object text."""
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fenced:
        text = fenced.group(1)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise LLMBadResponseError("Model did not return a JSON object")
    return text[start:end + 1]


class BaseProvider(ABC):
    def __init__(self, settings: ProviderSettings, transport: httpx.BaseTransport | None = None) -> None:
        self.settings = settings
        self._transport = transport

    @property
    def name(self) -> str:
        return self.settings.name

    def _client(self) -> httpx.Client:
        # Read timeout covers slow local model loads; connect timeout stays short.
        timeout = httpx.Timeout(self.settings.timeout_seconds, connect=min(10.0, self.settings.timeout_seconds))
        return httpx.Client(base_url=self.settings.base_url.rstrip("/"), timeout=timeout, transport=self._transport,
                            follow_redirects=False)

    def _post(self, path: str, payload: dict[str, Any], headers: dict[str, str]) -> tuple[dict[str, Any], int]:
        start = time.perf_counter()
        try:
            with self._client() as client:
                response = client.post(path, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise LLMTimeoutError(f"{self.name}: request timed out after {self.settings.timeout_seconds:.0f}s") from exc
        except httpx.HTTPError as exc:
            raise LLMUnavailableError(f"{self.name}: cannot reach provider ({type(exc).__name__})") from exc
        latency = int((time.perf_counter() - start) * 1000)
        self._raise_for_status(response)
        try:
            return response.json(), latency
        except ValueError as exc:
            raise LLMBadResponseError(f"{self.name}: response is not JSON") from exc

    def _get(self, path: str, headers: dict[str, str]) -> dict[str, Any]:
        try:
            with self._client() as client:
                response = client.get(path, headers=headers)
        except httpx.TimeoutException as exc:
            raise LLMTimeoutError(f"{self.name}: request timed out") from exc
        except httpx.HTTPError as exc:
            raise LLMUnavailableError(f"{self.name}: cannot reach provider ({type(exc).__name__})") from exc
        self._raise_for_status(response)
        return response.json()

    def _raise_for_status(self, response: httpx.Response) -> None:
        code = response.status_code
        if code < 400:
            return
        # Provider error bodies can echo request content; keep only a short, redacted summary.
        detail = _safe_detail(response)
        if code in (401, 403):
            raise LLMAuthError(f"{self.name}: authentication rejected ({code})")
        if code == 429:
            retry_after = response.headers.get("retry-after")
            try:
                wait = float(retry_after) if retry_after else None
            except ValueError:
                wait = None
            raise LLMRateLimitError(f"{self.name}: rate limited", retry_after=wait)
        if code in (408, 504):
            raise LLMTimeoutError(f"{self.name}: upstream timeout ({code})")
        if code >= 500:
            raise LLMUnavailableError(f"{self.name}: provider error {code}")
        raise LLMBadRequestError(f"{self.name}: request rejected ({code}) {detail}".strip())

    def _auth_headers(self) -> dict[str, str]:
        return {}

    def _require_key(self) -> SecretStr:
        if self.settings.api_key is None:
            raise LLMAuthError(f"{self.name}: API key is not configured")
        return self.settings.api_key

    @abstractmethod
    def chat(self, request: LLMRequest, model: str) -> LLMResponse: ...

    @abstractmethod
    def list_models(self) -> list[str]: ...


def _safe_detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return ""
    message = ""
    if isinstance(body, dict):
        err = body.get("error", body)
        message = err.get("message", "") if isinstance(err, dict) else str(err)
    message = re.sub(r"sk-[A-Za-z0-9\-_]+|gsk_[A-Za-z0-9]+", "***", str(message))
    return message[:160]


def raise_unexpected(name: str, exc: Exception) -> LLMError:
    return LLMBadResponseError(f"{name}: unexpected response format ({type(exc).__name__})")

"""Provider-neutral LLM manager.

Every LLM call in the platform goes through ``LLMManager``. Per call it:

1. loads a fresh configuration snapshot (changes apply on the next call, no restart);
2. resolves the scope (an agent name, or ``default``) to an ordered chain of targets;
3. enforces input/output token limits and an overall deadline;
4. masks PII before any provider marked ``mask_pii`` (all non-local ones by default);
5. tries each target with bounded retries and backoff; auth/bad-request errors skip straight
   to the next fallback; a per-provider circuit breaker skips providers that keep failing;
6. validates structured output against a Pydantic model, with one repair attempt;
7. redacts credential-shaped text from responses;
8. records one metadata row per attempt (never prompt or response text).
"""

from __future__ import annotations

import json
import random
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel, SecretStr, ValidationError

from app.logging_config import get_logger
from llm.guardrails import clean_output, scan_for_injection
from llm.pii import PIIMasker
from llm.providers import ProviderSettings
from llm.providers.base import extract_json_text, strip_reasoning
from llm.registry import build_provider
from llm.types import (
    AttemptRecord,
    CallResult,
    ChatMessage,
    LLMAllProvidersFailedError,
    LLMBadResponseError,
    LLMConfigError,
    LLMError,
    LLMInputTooLargeError,
    LLMRequest,
    LLMResponse,
)

logger = get_logger(__name__)
T = TypeVar("T", bound=BaseModel)

KEYLESS_KINDS = frozenset({"ollama", "mock"})
DEFAULT_SCOPE = "default"
# Time kept back for each fallback behind the current target.
FALLBACK_RESERVE_SECONDS = 20.0


def estimate_tokens(request: LLMRequest) -> int:
    """Conservative token estimate (about 3 characters per token for English text and JSON)."""
    chars = len(request.system) + sum(len(m.content) for m in request.messages)
    if request.json_schema is not None:
        chars += len(json.dumps(request.json_schema))  # Ollama/OpenAI send the schema too
    return chars // 3 + 16 * (len(request.messages) + 1)


# ----------------------------------------------------------- configuration
@dataclass(frozen=True)
class ProviderRuntime:
    name: str
    kind: str
    base_url: str
    api_key: SecretStr | None
    enabled: bool
    is_local: bool
    mask_pii: bool
    default_model: str
    timeout_seconds: float
    max_retries: int
    structured_output: str
    requires_key: bool
    context_window: int | None = None  # tokens; None = unknown/provider-managed

    @property
    def credential_ok(self) -> bool:
        return self.api_key is not None or not self.requires_key


@dataclass(frozen=True)
class Target:
    provider: str
    model: str


@dataclass(frozen=True)
class ScopeConfig:
    scope: str
    targets: tuple[Target, ...]  # primary first, then fallbacks
    temperature: float = 0.0
    max_tokens: int = 1024
    deadline_seconds: float = 300.0
    max_retries: int = 2
    enabled: bool = True


@dataclass(frozen=True)
class RuntimeConfig:
    providers: dict[str, ProviderRuntime]
    scopes: dict[str, ScopeConfig]
    version: str = ""

    def scope(self, name: str) -> ScopeConfig:
        cfg = self.scopes.get(name)
        if cfg is not None and cfg.enabled:
            return cfg
        default = self.scopes.get(DEFAULT_SCOPE)
        if default is None:
            raise LLMConfigError("No default LLM configuration")
        return default


# ---------------------------------------------------------- circuit breaker
@dataclass
class _Breaker:
    failures: int = 0
    open_until: float = 0.0


class CircuitBreaker:
    """Keyed by "provider/model": one broken model does not block a healthy fallback on the same
    provider. After the cooldown the next call is let through again (half-open)."""

    def __init__(self, threshold: int = 3, cooldown_seconds: float = 30.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.threshold = threshold
        self.cooldown = cooldown_seconds
        self.clock = clock
        self._state: dict[str, _Breaker] = {}
        self._lock = threading.Lock()

    def is_open(self, name: str) -> bool:
        with self._lock:
            b = self._state.get(name)
            return bool(b and b.open_until > self.clock())

    def success(self, name: str) -> None:
        with self._lock:
            self._state.pop(name, None)

    def reset_provider(self, provider: str) -> None:
        with self._lock:
            for key in [k for k in self._state if k.split("/", 1)[0] == provider]:
                self._state.pop(key)

    def failure(self, name: str) -> None:
        with self._lock:
            b = self._state.setdefault(name, _Breaker())
            b.failures += 1
            if b.failures >= self.threshold:
                b.open_until = self.clock() + self.cooldown
                b.failures = 0
                logger.warning("LLM circuit opened", extra={"provider": name, "cooldown_s": self.cooldown})

    def snapshot(self) -> dict[str, float]:
        now = self.clock()
        with self._lock:
            return {k: round(v.open_until - now, 1) for k, v in self._state.items() if v.open_until > now}


# ------------------------------------------------------------------ manager
@dataclass
class _Outcome:
    response: LLMResponse | None = None
    parsed: Any = None
    attempts: list[AttemptRecord] = field(default_factory=list)


class LLMManager:
    def __init__(
        self,
        config_loader: Callable[[], RuntimeConfig],
        *,
        max_input_chars: int = 24_000,
        max_output_tokens: int = 2_048,
        allow_mock: bool = True,
        call_logger: Callable[[list[dict[str, Any]]], None] | None = None,
        transport_factory: Callable[[str], httpx.BaseTransport | None] | None = None,
        breaker: CircuitBreaker | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config_loader = config_loader
        self.max_input_chars = max_input_chars
        self.max_output_tokens = max_output_tokens
        self.allow_mock = allow_mock
        self.call_logger = call_logger
        self.transport_factory = transport_factory or (lambda _name: None)
        self.breaker = breaker or CircuitBreaker()
        self.sleep = sleep
        self.clock = clock

    # ---------------------------------------------------------- public API
    def complete(self, request: LLMRequest, *, scope: str = DEFAULT_SCOPE, mask_terms: Iterable[str] = (),
                 user_id: str | None = None) -> CallResult:
        return self._run(request, scope=scope, mask_terms=mask_terms, user_id=user_id, schema=None)[0]

    def structured(self, request: LLMRequest, schema: type[T], *, scope: str = DEFAULT_SCOPE,
                   mask_terms: Iterable[str] = (), user_id: str | None = None) -> tuple[T, CallResult]:
        request = replace(request, json_schema=schema.model_json_schema(), schema_name=schema.__name__)
        result, parsed = self._run(request, scope=scope, mask_terms=mask_terms, user_id=user_id, schema=schema)
        return parsed, result

    def provider(self, name: str, *, config: RuntimeConfig | None = None, timeout: float | None = None):  # type: ignore[no-untyped-def]
        config = config or self.config_loader()
        runtime = config.providers.get(name)
        if runtime is None:
            raise LLMConfigError(f"Unknown provider: {name}")
        return build_provider(self._settings(runtime, timeout), self.transport_factory(name))

    # ------------------------------------------------------------- internals
    @staticmethod
    def _settings(p: ProviderRuntime, timeout: float | None = None) -> ProviderSettings:
        return ProviderSettings(name=p.name, kind=p.kind, base_url=p.base_url, api_key=p.api_key,
                                timeout_seconds=min(p.timeout_seconds, timeout) if timeout else p.timeout_seconds,
                                structured_output=p.structured_output, is_local=p.is_local,
                                context_window=p.context_window)

    def _check_size(self, request: LLMRequest) -> None:
        size = len(request.system) + sum(len(m.content) for m in request.messages)
        if size > self.max_input_chars:
            raise LLMInputTooLargeError(
                f"Prompt is {size:,} characters; the limit is {self.max_input_chars:,}. Summarise or split the input.")

    def _skip_reason(self, target: Target, p: ProviderRuntime | None) -> str | None:
        if p is None:
            return "unknown_provider"
        if not p.enabled:
            return "disabled"
        if p.kind == "mock" and not self.allow_mock:
            return "mock_not_allowed"
        if not p.credential_ok:
            return "missing_credentials"
        if not target.model:
            return "no_model"
        if self.breaker.is_open(f"{p.name}/{target.model}"):
            return "circuit_open"
        return None

    def _backoff(self, attempt: int, error: LLMError) -> float:
        if error.retry_after:
            return min(error.retry_after, 30.0)
        return min(0.5 * 2 ** (attempt - 1), 8.0) + random.uniform(0, 0.25)

    def _run(self, request: LLMRequest, *, scope: str, mask_terms: Iterable[str], user_id: str | None,
             schema: type[BaseModel] | None) -> tuple[CallResult, Any]:
        self._check_size(request)
        config = self.config_loader()
        scope_cfg = config.scope(scope)
        request = replace(request, temperature=scope_cfg.temperature,
                          max_tokens=min(request.max_tokens or scope_cfg.max_tokens, scope_cfg.max_tokens,
                                         self.max_output_tokens))
        request_id = str(uuid.uuid4())
        flags = scan_for_injection(" ".join(m.content for m in request.messages if m.role == "user")).flags
        deadline = self.clock() + scope_cfg.deadline_seconds
        attempts: list[AttemptRecord] = []
        masked_count = 0

        # Pass 1: decide which targets are usable (skips are recorded, not retried).
        usable: list[tuple[Target, ProviderRuntime, bool]] = []
        seen: set[tuple[str, str]] = set()
        for index, target in enumerate(scope_cfg.targets):
            if (target.provider, target.model) in seen:
                continue
            seen.add((target.provider, target.model))
            runtime = config.providers.get(target.provider)
            reason = self._skip_reason(target, runtime)
            if reason is not None:
                attempts.append(AttemptRecord(target.provider, target.model, 0, "SKIPPED", reason, None, index > 0))
                continue
            assert runtime is not None
            usable.append((target, runtime, index > 0))

        # Pass 2: try them in order. Each target may only use the time that is left after keeping a
        # reserve for the fallbacks behind it, so a slow primary can never starve the fallback.
        for position, (target, runtime, is_fallback) in enumerate(usable):
            reserve = FALLBACK_RESERVE_SECONDS * (len(usable) - position - 1)
            target_deadline = deadline - reserve
            if self.clock() >= target_deadline:
                attempts.append(AttemptRecord(target.provider, target.model, 0, "SKIPPED", "deadline", None,
                                              is_fallback))
                continue
            masker = PIIMasker(extra_terms=tuple(mask_terms)) if runtime.mask_pii else None
            outgoing = request
            if masker is not None:
                outgoing = replace(request, system=masker.mask(request.system),
                                   messages=tuple(ChatMessage(m.role, masker.mask(m.content)) for m in request.messages))
                masked_count = max(masked_count, masker.count)
            outcome = self._try_target(outgoing, target, runtime, scope_cfg, target_deadline, is_fallback, masker,
                                       schema)
            attempts.extend(outcome.attempts)
            if outcome.response is not None:
                result = CallResult(response=outcome.response, attempts=attempts, request_id=request_id,
                                    pii_masked=masked_count, injection_flags=flags, used_fallback=is_fallback)
                self._log(result, scope, user_id)
                return result, outcome.parsed

        failed = CallResult(response=LLMResponse("", "", ""), attempts=attempts, request_id=request_id,
                            pii_masked=masked_count, injection_flags=flags)
        self._log(failed, scope, user_id)
        summary = "; ".join(f"{a.provider}/{a.model}: {a.error_type}" for a in attempts if a.status != "SUCCESS")
        raise LLMAllProvidersFailedError(f"All LLM providers failed for scope '{scope_cfg.scope}' ({summary})",
                                         attempts)

    def _try_target(self, request: LLMRequest, target: Target, runtime: ProviderRuntime, scope_cfg: ScopeConfig,
                    deadline: float, is_fallback: bool, masker: PIIMasker | None,
                    schema: type[BaseModel] | None) -> _Outcome:
        outcome = _Outcome()
        if runtime.context_window:
            needed = estimate_tokens(request) + request.max_tokens
            if needed > runtime.context_window:
                # Sending it anyway would make the server silently drop the start of the prompt,
                # including the system rules. Refuse and let a fallback with a larger window try.
                outcome.attempts.append(AttemptRecord(target.provider, target.model, 0, "FAILED",
                                                      "context_overflow", None, is_fallback))
                return outcome
        retries = max(0, min(scope_cfg.max_retries, runtime.max_retries))
        repaired = False
        attempt = 0
        known = (runtime.api_key.get_secret_value(),) if runtime.api_key else ()
        while attempt <= retries:
            attempt += 1
            remaining = deadline - self.clock()
            if remaining <= 0:
                outcome.attempts.append(AttemptRecord(target.provider, target.model, attempt, "FAILED", "deadline",
                                                      None, is_fallback))
                return outcome
            provider = build_provider(self._settings(runtime, remaining), self.transport_factory(runtime.name))
            sent_at = self.clock()
            try:
                response = provider.chat(request, target.model)
                raw = strip_reasoning(response.text)
                text, _ = clean_output(masker.unmask(raw) if masker else raw, known)
                parsed = self._parse(text, schema) if schema is not None else None
            except LLMBadResponseError as exc:
                outcome.attempts.append(AttemptRecord(target.provider, target.model, attempt, "FAILED",
                                                      exc.error_type, None, is_fallback))
                if schema is not None and not repaired:
                    repaired, attempt = True, attempt - 1  # one free repair turn on the same target
                    request = replace(request, messages=(*request.messages, ChatMessage(
                        "user", "Your previous reply was not valid JSON for the required schema "
                                f"({str(exc)[:200]}). Reply again with only the JSON object.")))
                    continue
                return outcome
            except LLMError as exc:
                outcome.attempts.append(AttemptRecord(target.provider, target.model, attempt, "FAILED",
                                                      exc.error_type, int((self.clock() - sent_at) * 1000),
                                                      is_fallback))
                if exc.error_type in ("timeout", "unavailable"):
                    self.breaker.failure(f"{runtime.name}/{target.model}")
                if not exc.retryable or attempt > retries:
                    return outcome
                if exc.error_type == "timeout" and runtime.is_local:
                    # A local model is slow because of the hardware, not a transient network problem:
                    # the same prompt would time out again, so go to the fallback instead of retrying.
                    return outcome
                wait = self._backoff(attempt, exc)
                if self.clock() + wait >= deadline:
                    return outcome
                self.sleep(wait)
                continue
            self.breaker.success(f"{runtime.name}/{target.model}")
            outcome.response = replace(response, text=text)
            outcome.parsed = parsed
            outcome.attempts.append(AttemptRecord(target.provider, target.model, attempt, "SUCCESS", None,
                                                  response.latency_ms, is_fallback))
            return outcome
        return outcome

    @staticmethod
    def _parse(text: str, schema: type[BaseModel]) -> BaseModel:
        try:
            data = json.loads(extract_json_text(text))
            return schema.model_validate(data)
        except (ValueError, ValidationError) as exc:
            detail = exc.errors()[0]["msg"] if isinstance(exc, ValidationError) else str(exc)
            raise LLMBadResponseError(f"schema validation failed: {detail}") from exc

    def _log(self, result: CallResult, scope: str, user_id: str | None) -> None:
        if self.call_logger is None:
            return
        rows = []
        for a in result.attempts:
            is_success = a.status == "SUCCESS"
            rows.append({
                "request_id": result.request_id, "scope": scope, "provider": a.provider, "model": a.model,
                "attempt": a.attempt, "is_fallback": a.is_fallback, "status": a.status, "error_type": a.error_type,
                "latency_ms": a.latency_ms,
                "input_tokens": result.response.input_tokens if is_success else None,
                "output_tokens": result.response.output_tokens if is_success else None,
                "pii_masked": result.pii_masked, "injection_flags": result.injection_flags, "user_id": user_id,
            })
        try:
            self.call_logger(rows)
        except Exception:
            # Usage logging must not break analysis, but the failure is recorded.
            logger.exception("Failed to record LLM call log")

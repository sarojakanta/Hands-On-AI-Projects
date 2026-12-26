"""Provider-neutral request/response types and the error taxonomy every adapter maps into."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Role = Literal["system", "user", "assistant"]


@dataclass(frozen=True)
class ChatMessage:
    role: Role
    content: str


@dataclass(frozen=True)
class LLMRequest:
    messages: tuple[ChatMessage, ...]
    system: str = ""
    temperature: float = 0.0
    max_tokens: int = 1024
    # JSON Schema for structured output (None: free text).
    json_schema: dict[str, Any] | None = None
    schema_name: str = "response"


@dataclass(frozen=True)
class LLMResponse:
    text: str
    provider: str
    model: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    latency_ms: int = 0
    finish_reason: str | None = None
    is_mock: bool = False


@dataclass(frozen=True)
class AttemptRecord:
    provider: str
    model: str
    attempt: int
    status: str  # SUCCESS | FAILED | SKIPPED
    error_type: str | None = None
    latency_ms: int | None = None
    is_fallback: bool = False


@dataclass
class CallResult:
    response: LLMResponse
    attempts: list[AttemptRecord] = field(default_factory=list)
    request_id: str = ""
    pii_masked: int = 0
    injection_flags: list[str] = field(default_factory=list)
    used_fallback: bool = False


# ----------------------------------------------------------------- errors
class LLMError(Exception):
    """Base class. Messages are safe to log and show: they never contain credentials or prompts."""

    retryable: bool = False
    error_type: str = "llm_error"

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class LLMTimeoutError(LLMError):
    retryable, error_type = True, "timeout"


class LLMUnavailableError(LLMError):
    """Network failure or 5xx: worth retrying, then falling back."""

    retryable, error_type = True, "unavailable"


class LLMRateLimitError(LLMError):
    retryable, error_type = True, "rate_limited"


class LLMAuthError(LLMError):
    """Missing or rejected credentials. Not retryable; go to the next fallback."""

    error_type = "auth"


class LLMBadRequestError(LLMError):
    """The provider rejected the request (e.g. unknown model). Not retryable on the same target."""

    error_type = "bad_request"


class LLMBadResponseError(LLMError):
    """Unparseable or schema-invalid output."""

    error_type = "bad_response"


class LLMConfigError(LLMError):
    error_type = "config"


class LLMInputTooLargeError(LLMError):
    error_type = "input_too_large"


class LLMAllProvidersFailedError(LLMError):
    error_type = "all_failed"

    def __init__(self, message: str, attempts: list[AttemptRecord]) -> None:
        super().__init__(message)
        self.attempts = attempts

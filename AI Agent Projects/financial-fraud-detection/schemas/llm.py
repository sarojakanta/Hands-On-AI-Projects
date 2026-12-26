from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

ProviderKind = Literal["ollama", "openai", "anthropic", "openai_compatible", "mock"]
StructuredMode = Literal["json_schema", "json_object", "prompt"]
PROVIDER_NAME = r"^[a-z][a-z0-9_\-]{1,31}$"
MODEL_NAME = r"^[A-Za-z0-9][A-Za-z0-9._:/@\-]{0,127}$"


class ProviderRead(BaseModel):
    name: str
    kind: str
    base_url: str
    api_key_env: str | None
    credential_status: str  # configured | missing | not_required | invalid_name
    enabled: bool
    is_local: bool
    mask_pii: bool
    default_model: str
    timeout_seconds: int
    max_retries: int
    structured_output: str
    notes: str
    context_window: int | None = None
    circuit_open_seconds: float | None = None
    updated_at: datetime | None = None


class ProviderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=PROVIDER_NAME)
    kind: ProviderKind
    base_url: str = Field(default="", max_length=255)
    api_key_env: str | None = Field(default=None, max_length=64)
    enabled: bool = False
    is_local: bool = False
    mask_pii: bool = True
    default_model: str = Field(default="", max_length=128)
    timeout_seconds: int = Field(default=60, ge=1, le=900)
    max_retries: int = Field(default=2, ge=0, le=5)
    structured_output: StructuredMode = "json_object"
    notes: str = Field(default="", max_length=500)
    context_window: int | None = Field(default=None, ge=512, le=2_000_000)


class ProviderUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_url: str | None = Field(default=None, max_length=255)
    api_key_env: str | None = Field(default=None, max_length=64)
    enabled: bool | None = None
    is_local: bool | None = None
    mask_pii: bool | None = None
    default_model: str | None = Field(default=None, max_length=128)
    timeout_seconds: int | None = Field(default=None, ge=1, le=900)
    max_retries: int | None = Field(default=None, ge=0, le=5)
    structured_output: StructuredMode | None = None
    notes: str | None = Field(default=None, max_length=500)
    context_window: int | None = Field(default=None, ge=512, le=2_000_000)


class TargetModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: str = Field(pattern=PROVIDER_NAME)
    model: str = Field(pattern=MODEL_NAME)


class ScopeRead(BaseModel):
    scope: str
    provider: str
    model: str
    temperature: float
    max_tokens: int
    timeout_seconds: int
    max_retries: int
    fallbacks: list[TargetModel]
    is_enabled: bool
    notes: str
    updated_at: datetime | None = None


class ScopeUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: str = Field(pattern=PROVIDER_NAME)
    model: str = Field(pattern=MODEL_NAME)
    temperature: float = Field(default=0.0, ge=0, le=2)
    max_tokens: int = Field(default=1024, ge=16, le=32_000)
    timeout_seconds: int = Field(default=300, ge=5, le=1800, description="Overall deadline for one call")
    max_retries: int = Field(default=2, ge=0, le=5)
    fallbacks: list[TargetModel] = Field(default_factory=list, max_length=5)
    is_enabled: bool = True
    notes: str = Field(default="", max_length=500)


class ConnectionTest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: str | None = Field(default=None, pattern=MODEL_NAME)


class ConnectionTestResult(BaseModel):
    provider: str
    model: str
    ok: bool
    latency_ms: int | None = None
    error_type: str | None = None
    message: str = ""
    sample: str = ""


class PlaygroundRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str = Field(min_length=1, max_length=4000)
    system: str = Field(default="", max_length=2000)
    scope: str = Field(default="default", max_length=64)
    max_tokens: int = Field(default=256, ge=16, le=2048)


class AttemptRead(BaseModel):
    provider: str
    model: str
    attempt: int
    status: str
    error_type: str | None
    latency_ms: int | None
    is_fallback: bool


class PlaygroundResponse(BaseModel):
    text: str
    provider: str
    model: str
    is_mock: bool
    input_tokens: int | None
    output_tokens: int | None
    used_fallback: bool
    pii_masked: int
    injection_flags: list[str]
    attempts: list[AttemptRead]


class ScopeStatus(BaseModel):
    scope: str
    chain: list[dict[str, str | None]]  # provider, model, status ("ready" or a skip reason)


class UsageSummary(BaseModel):
    provider: str
    model: str
    calls: int
    successes: int
    failures: int
    avg_latency_ms: float | None
    input_tokens: int
    output_tokens: int

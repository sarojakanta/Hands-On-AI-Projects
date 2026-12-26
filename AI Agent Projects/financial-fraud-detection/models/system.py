"""Audit logs and LLM model configuration."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, Float, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, utcnow
from models.types import UTCDateTime


class AuditLog(UUIDPrimaryKeyMixin, Base):
    """Append-only audit trail. Never store secrets or raw tokens in ``details``."""

    __tablename__ = "audit_logs"
    __table_args__ = (Index("ix_audit_entity", "entity_type", "entity_id"),)

    occurred_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, index=True)
    actor_type: Mapped[str] = mapped_column(String(16))  # USER | AGENT | SYSTEM
    actor_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    action: Mapped[str] = mapped_column(String(64), index=True)
    entity_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    entity_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    outcome: Mapped[str] = mapped_column(String(16), default="SUCCESS")
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class ModelConfiguration(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """LLM provider/model per scope. scope='default' or an agent name.

    API keys are NOT stored here; they come from environment/secret store (Phase 4).
    """

    __tablename__ = "model_configurations"

    scope: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    provider: Mapped[str] = mapped_column(String(32))
    model_name: Mapped[str] = mapped_column(String(128))
    temperature: Mapped[float] = mapped_column(Float, default=0.0)
    max_tokens: Mapped[int] = mapped_column(Integer, default=1024)
    timeout_seconds: Mapped[int] = mapped_column(Integer, default=30)
    max_retries: Mapped[int] = mapped_column(Integer, default=2)
    # Ordered fallback chain: [{"provider": "groq", "model": "llama-3.1-8b-instant"}, ...]
    fallbacks: Mapped[list[dict[str, str]]] = mapped_column(JSON, default=list, server_default="[]")
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_by_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    notes: Mapped[str] = mapped_column(Text, default="")


class LLMProviderConfig(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A configured LLM endpoint. Holds the *name* of the env var with the key, never the key."""

    __tablename__ = "llm_providers"

    name: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(32))  # ollama | openai | anthropic | openai_compatible | mock
    base_url: Mapped[str] = mapped_column(String(255), default="")
    api_key_env: Mapped[str | None] = mapped_column(String(64), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    is_local: Mapped[bool] = mapped_column(Boolean, default=False)
    # Mask PII before sending. Defaults to True for anything that is not local.
    mask_pii: Mapped[bool] = mapped_column(Boolean, default=True)
    default_model: Mapped[str] = mapped_column(String(128), default="")
    timeout_seconds: Mapped[int] = mapped_column(Integer, default=60)
    max_retries: Mapped[int] = mapped_column(Integer, default=2)
    structured_output: Mapped[str] = mapped_column(String(16), default="json_object")  # json_schema|json_object|prompt
    # Context window in tokens. Prompts that would not fit are refused instead of being silently truncated.
    context_window: Mapped[int | None] = mapped_column(Integer, nullable=True)
    notes: Mapped[str] = mapped_column(Text, default="")
    updated_by_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)


class LLMCallLog(UUIDPrimaryKeyMixin, Base):
    """One row per provider attempt. Metadata only: prompts and responses are never stored."""

    __tablename__ = "llm_call_logs"
    __table_args__ = (Index("ix_llm_call_logs_provider_time", "provider", "occurred_at"),)

    occurred_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, index=True)
    request_id: Mapped[str] = mapped_column(String(36), index=True)  # groups attempts of one logical call
    scope: Mapped[str] = mapped_column(String(64))
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(128))
    attempt: Mapped[int] = mapped_column(Integer)
    is_fallback: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(16))  # SUCCESS | FAILED | SKIPPED
    error_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pii_masked: Mapped[int] = mapped_column(Integer, default=0)
    injection_flags: Mapped[list[str]] = mapped_column(JSON, default=list)
    user_id: Mapped[str | None] = mapped_column(String(36), nullable=True)


class RiskEngineSettings(UUIDPrimaryKeyMixin, Base):
    """Versioned, append-only risk configuration (thresholds, blend weights, rule overrides).

    The row with the highest ``version`` is active. Updating never edits a row, so every score
    can be traced back to the exact configuration that produced it (``config_version``).
    """

    __tablename__ = "risk_engine_settings"

    version: Mapped[int] = mapped_column(Integer, unique=True, index=True)
    config: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    created_by_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    comment: Mapped[str] = mapped_column(Text, default="")


class MLModelRecord(UUIDPrimaryKeyMixin, Base):
    """Registry of trained fraud models. Exactly one row may be active at a time."""

    __tablename__ = "ml_models"

    version: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    algorithm: Mapped[str] = mapped_column(String(128))
    trained_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    training_rows: Mapped[int] = mapped_column(Integer)
    feature_names: Mapped[list[str]] = mapped_column(JSON)
    metrics: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    artifact_dir: Mapped[str] = mapped_column(String(512))
    # SHA-256 per artefact file, verified before any file is loaded.
    artifact_hashes: Mapped[dict[str, str]] = mapped_column(JSON)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    trained_by_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)


class RateLimitCounter(Base):
    """Fixed-window hit counters for the database rate-limit store (shared by API processes).
    ``window`` is ``floor(epoch_seconds / window_seconds)``. Old windows are pruned by cleanup."""

    __tablename__ = "rate_limit_counters"

    key: Mapped[str] = mapped_column(String(160), primary_key=True)
    window: Mapped[int] = mapped_column(Integer, primary_key=True)
    count: Mapped[int] = mapped_column(Integer, default=0)

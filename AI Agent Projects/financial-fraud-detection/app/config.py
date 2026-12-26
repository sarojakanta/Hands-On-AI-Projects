"""Centralised application configuration.

All settings come from environment variables (or a local ``.env`` file).
Nothing environment-specific is hardcoded, so the same code runs locally,
in tests, and later inside containers.
"""

from __future__ import annotations

from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Environment(StrEnum):
    DEVELOPMENT = "development"
    TEST = "test"
    PRODUCTION = "production"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Application ---
    app_name: str = "SGen Financial Fraud Detection Platform"
    environment: Environment = Environment.DEVELOPMENT
    debug: bool = False
    log_level: str = "INFO"
    log_json: bool = True

    # --- Paths: every persistent artefact lives under DATA_DIR (one volume later) ---
    data_dir: Path = PROJECT_ROOT / "data"

    # --- Database ---
    # Empty means "SQLite file inside data_dir". Set to a PostgreSQL URL later.
    database_url: str = ""
    database_echo: bool = False

    # --- API ---
    api_host: str = "127.0.0.1"
    api_port: int = 8000
    api_prefix: str = "/api/v1"
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:8501"])

    # --- Frontend ---
    api_base_url: str = "http://127.0.0.1:8000"

    # --- Authentication ---
    # Required in production. In development/test an ephemeral random key is generated at
    # startup when empty (tokens then become invalid whenever the API restarts).
    jwt_secret_key: SecretStr = SecretStr("")
    jwt_algorithm: Literal["HS256", "HS384", "HS512"] = "HS256"
    jwt_issuer: str = "fraud-platform"
    jwt_audience: str = "fraud-platform-api"
    access_token_expire_minutes: int = Field(default=15, ge=1, le=240)
    refresh_token_expire_days: int = Field(default=7, ge=1, le=90)
    password_min_length: int = Field(default=12, ge=8, le=128)

    # --- Brute-force protection ---
    max_failed_logins: int = Field(default=5, ge=1, le=50)
    lockout_minutes: int = Field(default=15, ge=1, le=1440)
    login_rate_limit_per_minute: int = Field(default=10, ge=1)  # per client IP
    api_rate_limit_per_minute: int = Field(default=600, ge=1)  # per client IP, all endpoints
    # memory: per process (fine for one API process). database: login/refresh limits shared by all
    # processes using the same database. The general API limit always stays per process.
    rate_limit_store: Literal["memory", "database"] = "memory"
    # Reverse proxies whose X-Forwarded-For header is trusted for the client IP (rate limits, audit).
    trusted_proxies: list[str] = Field(default_factory=list)
    # Request body limit for everything except document uploads (those use RAG_MAX_UPLOAD_MB).
    max_request_body_kb: int = Field(default=1024, ge=16, le=102_400)
    # Expired or revoked token rows older than this are deleted (at startup and by `cleanup-tokens`).
    token_retention_days: int = Field(default=7, ge=0, le=365)
    # Mark agent runs left RUNNING by a stopped API process as FAILED at startup (one API process only).
    recover_runs_on_startup: bool = True

    # --- LLM (only bootstrap defaults; live configuration is stored in the database) ---
    ollama_base_url: str = "http://localhost:11434"
    llm_default_provider: str = "ollama"
    llm_default_model: str = "llama3.1:latest"
    # Default model of each built-in cloud provider, used when its row is first created. Later
    # changes are made on LLM Settings -> Providers (the database row wins over these).
    openai_default_model: str = Field(default="gpt-4o-mini", min_length=1, max_length=128)
    anthropic_default_model: str = Field(default="claude-haiku-4-5-20251001", min_length=1, max_length=128)
    groq_default_model: str = Field(default="qwen/qwen3.8-27b", min_length=1, max_length=128)
    openrouter_default_model: str = Field(default="openai/gpt-4o-mini", min_length=1, max_length=128)
    llm_max_input_chars: int = Field(default=24_000, ge=1_000, le=400_000)
    # Development overrides for slow hardware (unset = use the values stored in the database).
    # 0 = off.
    llm_timeout_override_seconds: int = Field(default=0, ge=0, le=3600)  # every provider call
    llm_deadline_override_seconds: int = Field(default=0, ge=0, le=7200)  # every scope (per agent call)
    llm_max_output_tokens: int = Field(default=2_048, ge=16, le=32_000)
    # Extra hosts allowed over plain http (local model servers). Remote providers must use https.
    llm_local_hosts: list[str] = Field(default_factory=lambda: ["localhost", "127.0.0.1", "::1",
                                                                "host.docker.internal"])

    # --- RAG (embedding choice is env-level: changing it requires `python -m app.cli reindex-knowledge`) ---
    rag_embedding_provider: Literal["ollama", "sentence_transformers", "hash"] = "ollama"
    rag_embedding_model: str = "qwen3-embedding:0.6b"
    rag_max_upload_mb: int = Field(default=20, ge=1, le=200)
    # Search ranks the chunks a user may read exactly (cosine) up to this many; above it, Chroma's
    # approximate index is used. Exact ranking cannot be starved by large unapproved drafts.
    rag_exact_search_max_chunks: int = Field(default=20_000, ge=0, le=1_000_000)
    rag_chunk_chars: int = Field(default=1200, ge=200, le=8000)
    rag_chunk_overlap: int = Field(default=200, ge=0, le=2000)
    rag_min_score: float = Field(default=0.45, ge=0, le=1)
    rag_top_k: int = Field(default=5, ge=1, le=20)
    # Four-eyes: when true, the uploader of a version cannot approve it.
    rag_require_separate_approver: bool = False

    # --- Multi-agent investigations ---
    agent_max_attempts: int = Field(default=2, ge=1, le=5)  # per agent, per run
    agent_max_steps: int = Field(default=40, ge=10, le=200)  # LangGraph recursion limit
    investigation_deadline_seconds: int = Field(default=1800, ge=30, le=7200)
    max_concurrent_investigations: int = Field(default=2, ge=1, le=20)
    max_proposed_actions: int = Field(default=4, ge=0, le=10)
    compliance_amount_threshold: float = Field(default=10_000, ge=0)

    # --- Human approval (Phase 8) ---
    # Four-eyes: the decider must not be the user who requested the action (or started the agent run).
    approval_four_eyes: bool = True

    # --- Customer confirmations (simulation) ---
    # Hold new transactions at or above this risk category and ask the customer "Was this you?".
    auto_hold_min_category: Literal["OFF", "HIGH", "CRITICAL"] = "CRITICAL"
    challenge_expiry_minutes: int = Field(default=15, ge=1, le=1440)

    # --- Knowledge graph (Phase 7) ---
    graph_max_hops: int = Field(default=3, ge=1, le=6)  # money-flow path length
    graph_ring_min_members: int = Field(default=3, ge=2, le=20)
    graph_hub_max_customers: int = Field(default=25, ge=3, le=1000)  # shared by more = hub, links nobody
    graph_view_max_nodes: int = Field(default=120, ge=10, le=1000)
    graph_flow_window_hours: float = Field(default=72, gt=0, le=720)  # max delay between chained payments

    # --- Synthetic data ---
    synthetic_seed: int = 42
    synthetic_customers: int = 200
    synthetic_days: int = 90

    @field_validator("log_level")
    @classmethod
    def _upper_log_level(cls, value: str) -> str:
        value = value.upper()
        if value not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError(f"Invalid log level: {value}")
        return value

    @property
    def jwt_min_secret_length(self) -> int:
        # RFC 7518 3.2: HMAC key at least as long as the hash output.
        return {"HS256": 32, "HS384": 48, "HS512": 64}[self.jwt_algorithm]

    @model_validator(mode="after")
    def _production_requirements(self) -> Settings:
        secret = self.jwt_secret_key.get_secret_value()
        minimum = self.jwt_min_secret_length
        if "*" in self.cors_origins:
            # Browsers reject "*" with credentials, and it would let any site call the API with a token.
            raise ValueError("CORS_ORIGINS must list explicit origins; '*' is not allowed")
        if self.environment == Environment.PRODUCTION:
            if len(secret) < minimum:
                raise ValueError(f"JWT_SECRET_KEY must be set (at least {minimum} characters) in production")
            if self.debug:
                raise ValueError("DEBUG must be false in production")
            if not self.approval_four_eyes:
                raise ValueError("APPROVAL_FOUR_EYES cannot be disabled in production")
            if self.llm_timeout_override_seconds or self.llm_deadline_override_seconds:
                raise ValueError("LLM_TIMEOUT/DEADLINE_OVERRIDE_SECONDS are development settings; remove them")
            if not self.log_json:
                raise ValueError("LOG_JSON must be true in production (structured logs)")
        if secret and len(secret) < minimum:
            raise ValueError(f"JWT_SECRET_KEY must be at least {minimum} characters for {self.jwt_algorithm}")
        return self

    @property
    def is_production(self) -> bool:
        return self.environment == Environment.PRODUCTION

    @property
    def resolved_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite:///{(self.data_dir / 'fraud_platform.db').as_posix()}"

    @property
    def synthetic_dir(self) -> Path:
        return self.data_dir / "synthetic"

    @property
    def models_dir(self) -> Path:
        """Trained ML artefacts. Only files written by this application are ever loaded from here."""
        return self.data_dir / "models"

    @property
    def chroma_dir(self) -> Path:
        return self.data_dir / "chroma"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    def ensure_directories(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.synthetic_dir.mkdir(parents=True, exist_ok=True)
        self.models_dir.mkdir(parents=True, exist_ok=True)
        self.uploads_dir.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    return Settings()

"""Application settings loaded from environment variables / .env.

Secrets are wrapped in ``SecretStr`` so they never appear in ``repr`` or logs.
"""
import os
import secrets
from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parents[2]
DATA_DIR = BASE_DIR / "data"


class Settings(BaseSettings):
    """Typed settings. Every value can be overridden through the environment."""

    model_config = SettingsConfigDict(env_file=str(BASE_DIR / ".env"), extra="ignore", case_sensitive=False)

    app_name: str = "SGen Multiagentic Hospital Front Door Platform"
    hospital_name: str = "Greenfield City Hospital"
    copyright_holder: str = "Sarojakanta Pattanayak"
    app_env: str = "development"
    log_level: str = "INFO"

    # secrets
    secret_key: SecretStr = SecretStr("")
    demo_staff_password: SecretStr = SecretStr("")
    demo_show_otp: bool = False

    # database
    database_url: str = "sqlite:///./data/hospital.db"

    # session / auth policy
    session_ttl_minutes: int = 120
    verification_ttl_minutes: int = 30
    staff_token_ttl_minutes: int = 60
    otp_ttl_seconds: int = 300
    otp_max_attempts: int = 5
    otp_resend_cooldown_seconds: int = 30
    otp_max_sends_per_hour: int = 5
    default_country_code: str = "+91"

    # appointment policy
    late_change_hours: int = 24
    booking_lead_minutes: int = 30
    slot_hold_minutes: int = 10
    slot_horizon_days: int = 14

    # RAG
    chroma_dir: str = "./data/chroma"
    embedding_model: str = "sentence-transformers/all-MiniLM-L6-v2"
    rag_min_confidence: float = 0.35
    rag_top_k: int = 4
    rag_llm_context_chunks: int = 3  # chunks sent to the LLM when composing an answer (fewer = faster)
    rag_answer_cache_size: int = 256  # cached grounded answers (0 disables the cache)
    rag_answer_cache_ttl_seconds: int = 3600
    rag_warmup_on_startup: bool = True  # pre-answer the portal's sample questions in the background

    # Knowledge-base management (admin uploads)
    kb_upload_dir: str = "./data/knowledge_base"  # documents added through the admin portal
    kb_import_roots: str = "./data/import"  # server folders the admin may import from (';' separated)
    kb_max_file_mb: int = 10
    kb_max_text_chars: int = 1_000_000
    kb_url_timeout_seconds: float = 15.0
    kb_url_allow_private: bool = False  # never fetch loopback/private/link-local addresses (SSRF guard)

    # LLM
    llm_provider: str = "mock"
    llm_model: str = ""
    llm_fallback_providers: str = ""
    llm_timeout_seconds: float = 30.0
    llm_temperature: float = 0.1
    llm_allow_external: bool = True
    llm_max_input_chars: int = 24000  # prompt budget across all messages (system messages are kept)
    llm_max_output_tokens: int = 2048  # hard cap on any completion's max_tokens

    # Per-provider default models. LLM_MODEL, when set, overrides the primary provider's default.
    ollama_default_model: str = "llama3.1:8b"
    openai_default_model: str = "gpt-4o-mini"
    anthropic_default_model: str = "claude-haiku-4-5-20251001"
    groq_default_model: str = "qwen/qwen3.8-27b"
    openrouter_default_model: str = "openai/gpt-4o-mini"
    ollama_base_url: str = "http://localhost:11434"
    ollama_keep_alive: str = "30m"  # keep the model loaded between requests (avoids reload latency)
    ollama_keep_warm_interval_seconds: int = 600  # while the API runs, renew keep_alive this often (0 = off)
    openai_api_key: SecretStr = SecretStr("")
    anthropic_api_key: SecretStr = SecretStr("")
    groq_api_key: SecretStr = SecretStr("")
    openrouter_api_key: SecretStr = SecretStr("")

    # Patient notifications (e-mail and SMS)
    # "auto" uses the real provider when its credentials are set, otherwise the simulated one.
    email_provider: str = "auto"  # auto | smtp | mock
    sms_provider: str = "auto"  # auto | twilio | mock
    email_from: str = ""
    email_from_name: str = "Greenfield City Hospital"
    email_app_password: SecretStr = SecretStr("")  # Gmail: an App Password (spaces are ignored)
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 465
    smtp_security: str = "ssl"  # ssl (port 465) | starttls (port 587) | none
    smtp_username: str = ""  # defaults to EMAIL_FROM
    smtp_timeout_seconds: float = 20.0
    twilio_account_sid: str = ""
    twilio_auth_token: SecretStr = SecretStr("")
    twilio_api_key_sid: str = ""  # optional: API key instead of the auth token
    twilio_api_key_secret: SecretStr = SecretStr("")
    twilio_from_number: str = ""
    twilio_messaging_service_sid: str = ""
    twilio_base_url: str = "https://api.twilio.com"
    twilio_timeout_seconds: float = 15.0
    # Comma-separated phones/e-mails that may receive real messages (empty = anyone). A demo safety net.
    notify_allowed_recipients: str = ""
    otp_delivery: str = "demo"  # demo: code shown on screen | twilio: real SMS, on-screen code if it fails
    notification_delivery: str = "background"  # background: queued, sent by the worker | inline: sent at once
    notification_worker_enabled: bool = True
    notification_worker_interval_seconds: int = 10
    notification_max_attempts: int = 5
    notification_retry_base_seconds: int = 30  # 30 s, 60 s, 2 min, 4 min ... (capped at 1 h)
    reminder_offsets_hours: str = "24,2"  # reminders this many hours before each confirmed appointment

    # Agentic mode: the LLM chooses tools and arguments inside each agent (deterministic code otherwise).
    agent_mode: str = "deterministic"  # deterministic | agentic
    agentic_agents: str = ""  # agents using agentic mode, comma separated ("all" = every agent that supports it)
    agent_max_steps: int = 4  # LLM steps per agent turn (each step may call tools)
    agent_timeout_seconds: float = 150.0  # whole agent turn; falls back to the deterministic agent when exceeded
    # One tool-calling LLM request. Longer than LLM_TIMEOUT_SECONDS: on a CPU the first request with the tool
    # definitions can take 30-50 s while the model reads them.
    agent_llm_timeout_seconds: float = 120.0
    agent_tool_result_chars: int = 3000  # tool results are trimmed to this size before going back to the LLM
    agent_history_messages: int = 8  # recent conversation messages given to the LLM

    # OIDC (optional)
    oidc_issuer: str = ""
    oidc_jwks_url: str = ""
    oidc_audience: str = ""

    # rate limits: requests per window
    rate_limit_enabled: bool = True
    rate_limit_chat: int = 40
    rate_limit_auth: int = 10
    rate_limit_window_seconds: int = 60

    # hospital emergency information (synthetic)
    emergency_number: str = "112"
    hospital_emergency_line: str = "+91-80-5550-0100"

    @property
    def sqlalchemy_url(self) -> str:
        """Database URL with relative SQLite paths anchored at the project root."""
        url = self.database_url
        prefix = "sqlite:///"
        if url.startswith(prefix) and not url.startswith("sqlite:////") and ":memory:" not in url:
            rel = url[len(prefix):]
            if not Path(rel).is_absolute():
                path = (BASE_DIR / rel).resolve()
                path.parent.mkdir(parents=True, exist_ok=True)
                return prefix + path.as_posix()
        return url

    @property
    def chroma_path(self) -> Path:
        p = Path(self.chroma_dir)
        return p if p.is_absolute() else (BASE_DIR / p).resolve()

    @staticmethod
    def _project_path(value: str) -> Path:
        p = Path(value.strip())
        return p if p.is_absolute() else (BASE_DIR / p).resolve()

    @property
    def kb_upload_path(self) -> Path:
        return self._project_path(self.kb_upload_dir)

    @property
    def kb_import_paths(self) -> list[Path]:
        return [self._project_path(v) for v in self.kb_import_roots.split(";") if v.strip()]

    @property
    def secret(self) -> str:
        return self.secret_key.get_secret_value()


@lru_cache
def get_settings() -> Settings:
    """Return cached settings. Generates an ephemeral SECRET_KEY when none is configured.

    The generated key is exported to ``os.environ`` so MCP server subprocesses,
    which inherit the environment, validate tokens with the same key.
    """
    settings = Settings()
    if not settings.secret:
        generated = secrets.token_urlsafe(48)
        os.environ["SECRET_KEY"] = generated
        settings = Settings()
    return settings

"""Shared test configuration.

Environment is configured *before* the app is imported so that settings, the
SQLite file and the Chroma directory point to a throw-away temp directory.
MCP server subprocesses inherit this environment. No network or paid API is used.
"""
import os
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="hdf_tests_"))
os.environ.update({
    "DATABASE_URL": f"sqlite:///{(_TMP / 'test.db').as_posix()}",
    "CHROMA_DIR": str(_TMP / "chroma"),
    "SECRET_KEY": "test-secret-key-not-for-production-0123456789",
    "DEMO_STAFF_PASSWORD": "Test-Staff-Pass-1",
    "DEMO_SHOW_OTP": "true",
    "LLM_PROVIDER": "mock",
    "LLM_FALLBACK_PROVIDERS": "",
    "RATE_LIMIT_ENABLED": "false",
    "OTP_RESEND_COOLDOWN_SECONDS": "0",
    # The demo family shares one mobile number, and the hourly OTP cap counts per number.
    "OTP_MAX_SENDS_PER_HOUR": "1000",
    # Messaging is always simulated in tests: real Gmail/Twilio settings in .env never reach the suite.
    "EMAIL_PROVIDER": "mock",
    "SMS_PROVIDER": "mock",
    "OTP_DELIVERY": "demo",
    "SMTP_HOST": "127.0.0.1",
    "SMTP_PORT": "9",
    "EMAIL_FROM": "noreply@test.invalid",
    "EMAIL_APP_PASSWORD": "",
    "TWILIO_ACCOUNT_SID": "",
    "TWILIO_AUTH_TOKEN": "",
    "TWILIO_API_KEY_SID": "",
    "TWILIO_API_KEY_SECRET": "",
    "TWILIO_FROM_NUMBER": "",
    "TWILIO_MESSAGING_SERVICE_SID": "",
    "NOTIFY_ALLOWED_RECIPIENTS": "",
    "NOTIFICATION_WORKER_ENABLED": "false",
    "NOTIFICATION_DELIVERY": "inline",
    # Existing flows test the deterministic agents; agentic mode is tested with the scripted mock LLM.
    "AGENT_MODE": "deterministic",
    "AGENTIC_AGENTS": "",  # existing flows assert on the delivery result; the worker is tested directly
    "HF_HUB_OFFLINE": "1",
    "TRANSFORMERS_OFFLINE": "1",
    "LOG_LEVEL": "WARNING",
    "OIDC_JWKS_URL": "",
    # Pin model/limit settings so a developer's .env cannot change test expectations.
    "LLM_MODEL": "",
    "OLLAMA_DEFAULT_MODEL": "llama3.1:8b",
    "OPENAI_DEFAULT_MODEL": "gpt-4o-mini",
    "ANTHROPIC_DEFAULT_MODEL": "claude-haiku-4-5-20251001",
    "GROQ_DEFAULT_MODEL": "qwen/qwen3.8-27b",
    "OPENROUTER_DEFAULT_MODEL": "openai/gpt-4o-mini",
    "LLM_MAX_INPUT_CHARS": "24000",
    "LLM_MAX_OUTPUT_TOKENS": "2048",
    "LLM_ALLOW_EXTERNAL": "true",
    # Never let real API keys from .env reach the test suite (no paid calls, deterministic results).
    "OPENAI_API_KEY": "",
    "ANTHROPIC_API_KEY": "",
    "GROQ_API_KEY": "",
    "OPENROUTER_API_KEY": "",
    "OLLAMA_BASE_URL": "http://127.0.0.1:9",  # unreachable on purpose: tests never call Ollama either
    # Knowledge-base uploads go to throw-away folders, never the real data/knowledge_base.
    "KB_UPLOAD_DIR": str(_TMP / "knowledge_base"),
    "KB_IMPORT_ROOTS": str(_TMP / "import"),
    "KB_URL_ALLOW_PRIVATE": "false",
})
(_TMP / "import").mkdir(exist_ok=True)

import pytest  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.database.init import init_database  # noqa: E402
from app.database.session import new_session as new_db_session  # noqa: E402

STAFF_PASSWORD = "Test-Staff-Pass-1"
DEMO_PHONE = "+919966697165"  # the seeded demo family (Ravi, Meera, Sanjay) shares this number


@pytest.fixture(scope="session", autouse=True)
def _database():
    """Migrate (via Alembic) and seed the temp database once per test run."""
    get_settings.cache_clear()
    init_database()
    yield


@pytest.fixture(scope="session")
def client():
    """The real FastAPI app with all six MCP servers running as subprocesses (started once per run)."""
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:
        yield c


def new_session(client) -> dict:
    """Authorization header for a fresh anonymous portal session."""
    token = client.post("/api/v1/sessions").json()["session_token"]
    return {"Authorization": f"Bearer {token}"}


def staff_headers(client, role: str = "approver") -> dict:
    emails = {"admin": "asha.verma", "approver": "dev.malhotra", "support": "nisha.rao", "insurance_desk": "imran.sheikh"}
    r = client.post("/api/v1/staff/login", json={"email": f"{emails[role]}@greenfield-hospital.example",
                                                  "password": STAFF_PASSWORD})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.fixture
def db():
    session = new_db_session()
    try:
        yield session
    finally:
        session.rollback()
        session.close()

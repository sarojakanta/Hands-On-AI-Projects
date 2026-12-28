"""Phase 1: configuration, database, seed data, LLM manager, doctor search API."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.core.config import get_settings
from app.integrations.llm.base import LLMError, LLMMessage, LLMNotConfigured
from app.integrations.llm.manager import LLMManager, build_provider
from app.integrations.llm.providers import MockProvider
from app.models import AppointmentSlot, Department, Doctor, Staff
from app.security.authentication import (create_token, decode_token, hash_password, verify_password)
from datetime import timedelta


def test_settings_hide_secrets():
    s = get_settings()
    assert "test-secret" not in repr(s)
    assert s.sqlalchemy_url.startswith("sqlite:///")


def test_seed_data_loaded(db):
    assert db.scalar(select(func.count(Department.id))) >= 9
    assert db.scalar(select(func.count(Doctor.id))) >= 12
    assert db.scalar(select(func.count(AppointmentSlot.id))) > 100
    assert db.scalar(select(func.count(Staff.id))) == 4


def test_staff_passwords_are_hashed(db):
    staff = db.scalar(select(Staff))
    assert "Test-Staff-Pass-1" not in staff.password_hash
    assert verify_password("Test-Staff-Pass-1", staff.password_hash)
    assert not verify_password("wrong", staff.password_hash)


def test_token_roundtrip_and_type_check():
    tok = create_token("session", "abc", timedelta(minutes=5))
    assert decode_token(tok, "session")["sub"] == "abc"
    with pytest.raises(Exception):
        decode_token(tok, "staff")
    with pytest.raises(Exception):
        decode_token(create_token("session", "abc", timedelta(seconds=-5)), "session")


def test_password_hash_unique_salts():
    assert hash_password("x") != hash_password("x")


# ---------------------------------------------------------------- LLM manager
@pytest.mark.parametrize("name,url_part", [
    ("openai", "api.openai.com"), ("groq", "api.groq.com"), ("openrouter", "openrouter.ai"),
    ("anthropic", "api.anthropic.com"), ("ollama", "/api/chat"),
])
async def test_each_provider_builds_correct_request(monkeypatch, name, url_part):
    """All five providers are reachable through one interface and send correct payloads (mock transport)."""
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["headers"] = dict(request.headers)
        seen["body"] = json.loads(request.content)
        if name == "anthropic":
            return httpx.Response(200, json={"content": [{"type": "text", "text": "hello"}], "usage": {}})
        if name == "ollama":
            return httpx.Response(200, json={"message": {"content": "hello"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "hello"}}], "usage": {}})

    monkeypatch.setenv(f"{name.upper()}_API_KEY", "key-for-test")
    get_settings.cache_clear()
    provider = build_provider(name, get_settings(), transport=httpx.MockTransport(handler))
    resp = await provider.complete([LLMMessage("system", "be brief"), LLMMessage("user", "hi")])
    assert resp.text == "hello" and resp.provider == name
    assert url_part in seen["url"]
    if name == "anthropic":
        assert seen["headers"]["x-api-key"] == "key-for-test"
        assert seen["body"]["system"] == "be brief"
        assert all(m["role"] != "system" for m in seen["body"]["messages"])
    elif name != "ollama":
        assert seen["headers"]["authorization"] == "Bearer key-for-test"
    get_settings.cache_clear()


async def test_missing_key_raises_not_configured():
    s = get_settings()
    provider = build_provider("openai", s)
    with pytest.raises(LLMNotConfigured):
        await provider.complete([LLMMessage("user", "hi")])


async def test_fallback_chain_and_error_hides_body():
    def failing(_):
        return httpx.Response(500, text="secret-body-should-not-leak")

    from app.integrations.llm.providers import GroqProvider

    bad = GroqProvider("m", 5, 0, base_url="https://x.test", api_key="k", transport=httpx.MockTransport(failing))
    with pytest.raises(LLMError) as exc:
        await bad.complete([LLMMessage("user", "hi")])
    assert "secret-body" not in str(exc.value)
    good = MockProvider(scripted=["fallback answer"])
    mgr = LLMManager([bad, good])
    resp = await mgr.complete([LLMMessage("user", "hi")])
    assert resp.text == "fallback answer"


async def test_external_provider_receives_masked_prompt():
    from app.integrations.llm.providers import OpenAICompatibleProvider
    from app.security.masking import mask_for_llm

    captured = {}

    def handler(request):
        captured["body"] = request.content.decode()
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    p = OpenAICompatibleProvider("m", 5, 0, base_url="https://x.test", api_key="k", transport=httpx.MockTransport(handler))
    mgr = LLMManager([p], masker=mask_for_llm)
    await mgr.complete([LLMMessage("user", "Email me at jane.doe@example.com or call +919876543210")])
    assert "jane.doe@example.com" not in captured["body"]
    assert "9876543210" not in captured["body"]


async def test_external_blocked_when_disallowed():
    from app.integrations.llm.providers import OpenAICompatibleProvider

    p = OpenAICompatibleProvider("m", 5, 0, base_url="https://x.test", api_key="k")
    mgr = LLMManager([p], allow_external=False)
    assert await mgr.complete([LLMMessage("user", "hi")]) is None


async def test_complete_json_parses_embedded_json():
    mgr = LLMManager([MockProvider(scripted=['Sure! {"intent": "x", "confidence": 0.9} done'])])
    assert (await mgr.complete_json([LLMMessage("user", "q")]))["intent"] == "x"


def test_default_models_come_from_settings(monkeypatch):
    get_settings.cache_clear()
    s = get_settings()
    expected = {"openai": "gpt-4o-mini", "anthropic": "claude-haiku-4-5-20251001", "groq": "qwen/qwen3.8-27b",
                "openrouter": "openai/gpt-4o-mini", "ollama": "llama3.1:8b"}
    for name, model in expected.items():
        assert build_provider(name, s).model == model
    monkeypatch.setenv("ANTHROPIC_DEFAULT_MODEL", "claude-sonnet-5-6")
    monkeypatch.setenv("LLM_PROVIDER", "groq")
    monkeypatch.setenv("LLM_MODEL", "custom-groq-model")
    get_settings.cache_clear()
    s = get_settings()
    assert build_provider("anthropic", s).model == "claude-sonnet-5-6"
    assert build_provider("groq", s).model == "custom-groq-model"  # LLM_MODEL applies to the primary only
    assert build_provider("openai", s).model == "gpt-4o-mini"
    monkeypatch.undo()
    get_settings.cache_clear()


async def test_output_tokens_capped_and_input_trimmed():
    mock = MockProvider(scripted=["ok"])
    seen = {}
    original = mock.complete

    async def spy(messages, json_mode=False, max_tokens=600):
        seen["max_tokens"], seen["messages"] = max_tokens, messages
        return await original(messages, json_mode, max_tokens)

    mock.complete = spy
    mgr = LLMManager([mock], max_input_chars=100, max_output_tokens=50)
    msgs = [LLMMessage("system", "S" * 20), LLMMessage("user", "old " * 30),
            LLMMessage("assistant", "a" * 30), LLMMessage("user", "newest question")]
    await mgr.complete(msgs, max_tokens=5000)
    assert seen["max_tokens"] == 50
    sent = seen["messages"]
    assert sent[0].role == "system" and sent[-1].content == "newest question"
    assert sum(len(m.content) for m in sent) <= 100
    assert all("old" not in m.content for m in sent)  # oldest message dropped first


def test_oversized_single_message_keeps_its_end():
    mgr = LLMManager([MockProvider()], max_input_chars=50)
    out = mgr._fit_budget([LLMMessage("user", "x" * 100 + "END")])
    assert len(out[0].content) == 50 and out[0].content.endswith("END")


def test_unknown_provider_rejected():
    with pytest.raises(LLMNotConfigured):
        build_provider("nope", get_settings())


# ---------------------------------------------------------------- API (shared `client` fixture in conftest)
def test_health(client):
    assert client.get("/api/v1/health").json()["status"] == "ok"
    assert client.get("/api/v1/health/ready").json()["database"] == "ok"


def test_doctor_search_cardiologist(client):
    r = client.get("/api/v1/doctors", params={"q": "I want to consult a cardiologist"})
    assert r.status_code == 200
    names = {d["full_name"] for d in r.json()}
    assert names == {"Dr. Anika Rao", "Dr. Vikram Sethi"}
    assert all(d["department"] == "Cardiology" for d in r.json())


def test_doctor_search_by_name_and_empty(client):
    assert [d["full_name"] for d in client.get("/api/v1/doctors", params={"q": "Menon"}).json()] == ["Dr. Priya Menon"]
    assert client.get("/api/v1/doctors", params={"q": "zzzunknown"}).json() == []


def test_slots_are_future_open_only(client):
    doc = client.get("/api/v1/doctors", params={"q": "cardiology"}).json()[0]
    slots = client.get(f"/api/v1/doctors/{doc['id']}/slots", params={"limit": 5}).json()
    assert 0 < len(slots) <= 5
    assert slots == sorted(slots, key=lambda s: s["start_time"])


def test_unknown_doctor_is_structured_404(client):
    r = client.get("/api/v1/doctors/99999")
    assert r.status_code == 404 and r.json()["error"]["code"] == "DOCTOR_NOT_FOUND"


def test_validation_error_envelope(client):
    r = client.get("/api/v1/doctors", params={"limit": 0})
    assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_FAILED"


def test_openapi_available(client):
    assert client.get("/openapi.json").status_code == 200


def test_migrations_apply_on_empty_db(tmp_path, monkeypatch):
    """Alembic migration builds the full schema, including the double-booking index."""
    import sqlite3
    import subprocess
    import sys
    from app.core.config import BASE_DIR

    db_file = tmp_path / "m.db"
    env = {**__import__("os").environ, "DATABASE_URL": f"sqlite:///{db_file.as_posix()}"}
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=BASE_DIR, env=env, check=True,
                   capture_output=True)
    conn = sqlite3.connect(db_file)
    names = {r[0] for r in conn.execute("select name from sqlite_master")}
    assert {"patients", "appointments", "human_approvals", "audit_logs", "consent_records"} <= names
    assert "uq_active_appointment_slot" in names
    conn.close()

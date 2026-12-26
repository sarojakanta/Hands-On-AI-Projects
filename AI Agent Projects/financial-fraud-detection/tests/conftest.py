"""Shared fixtures. Every test session uses an isolated temp DATA_DIR and SQLite DB."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from services.synthetic_data.config import FraudInjection, GeneratorConfig

TEST_JWT_SECRET = "test-only-jwt-secret-" + "x" * 48
TEST_PASSWORD = "Corr3ct-Horse-Battery!"

SMALL_FRAUD = FraudInjection(
    account_takeover=2,
    unusual_transfer=2,
    rapid_repeated=2,
    new_beneficiary=2,
    unusual_card_purchase=2,
    unusual_location=2,
    money_mule_rings=1,
    mules_per_ring=3,
    victims_per_ring=3,
)


def small_config(seed: int = 7) -> GeneratorConfig:
    return GeneratorConfig(seed=seed, num_customers=60, num_merchants=40, days=30, fraud_window_days=10,
                           fraud=SMALL_FRAUD)


@pytest.fixture(scope="session")
def test_data_dir(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    data_dir = tmp_path_factory.mktemp("data")
    overrides = {
        "DATA_DIR": str(data_dir),
        "DATABASE_URL": f"sqlite:///{(data_dir / 'test.db').as_posix()}",
        "ENVIRONMENT": "test",
        "LOG_JSON": "false",
        "JWT_SECRET_KEY": TEST_JWT_SECRET,
        # Shared session app: high limits. Rate-limit tests build their own app with low limits.
        "LOGIN_RATE_LIMIT_PER_MINUTE": "100000",
        "API_RATE_LIMIT_PER_MINUTE": "100000",
        # Tests never call a real model: the default scope uses the mock provider, and the app's
        # HTTP transport for providers is replaced by fake_llm_transport (see `app` fixture).
        "LLM_DEFAULT_PROVIDER": "mock",
        "LLM_DEFAULT_MODEL": "mock-llm",
        # RAG: deterministic offline embeddings; low threshold because hash vectors score lower.
        "RAG_EMBEDDING_PROVIDER": "hash",
        "RAG_MIN_SCORE": "0.05",
        # Independent of a developer's .env timeout overrides.
        "LLM_TIMEOUT_OVERRIDE_SECONDS": "0",
        "LLM_DEADLINE_OVERRIDE_SECONDS": "0",
        "INVESTIGATION_DEADLINE_SECONDS": "1800",
    }
    previous = {k: os.environ.get(k) for k in overrides}
    os.environ.update(overrides)

    from app.config import get_settings
    from database.session import reset_engine

    get_settings.cache_clear()
    reset_engine()
    yield data_dir
    reset_engine()
    for key, value in previous.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    get_settings.cache_clear()


def alembic_config(url: str):  # type: ignore[no-untyped-def]
    from alembic.config import Config

    from app.config import PROJECT_ROOT

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url)
    cfg.attributes["configure_logger"] = False
    return cfg


@pytest.fixture(scope="session")
def migrated_db(test_data_dir: Path) -> str:
    """Schema created through Alembic (not create_all), so migrations are tested too."""
    from alembic import command

    from app.config import get_settings

    url = get_settings().resolved_database_url
    command.upgrade(alembic_config(url), "head")
    return url


@pytest.fixture(scope="session")
def seeded_db(migrated_db: str):  # type: ignore[no-untyped-def]
    from database.reference_data import seed_reference_data
    from database.session import get_session_factory
    from services.synthetic_data import SyntheticDataGenerator
    from services.synthetic_data.loader import load_dataset

    dataset = SyntheticDataGenerator(small_config()).generate()
    session = get_session_factory()()
    try:
        seed_reference_data(session)
        load_dataset(session, dataset)
        session.commit()
    finally:
        session.close()
    return dataset


@pytest.fixture
def db_session(migrated_db: str):  # type: ignore[no-untyped-def]
    from database.session import get_session_factory

    session = get_session_factory()()
    try:
        yield session
    finally:
        session.rollback()
        session.close()


LLM_REQUESTS: list[dict] = []  # type: ignore[type-arg]  # what the fake providers received (for assertions)


def fake_llm_transport(provider_name: str):  # type: ignore[no-untyped-def]
    """Answers like Ollama / OpenAI-compatible APIs; anything else fails like an unreachable host."""
    import json

    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        LLM_REQUESTS.append({"provider": provider_name, "path": request.url.path, "body": body,
                             "headers": dict(request.headers)})
        model = body.get("model", "")
        if model == "fake-down":
            raise httpx.ConnectError("refused", request=request)
        last = (body.get("messages") or [{}])[-1].get("content", "")
        if request.url.path.endswith("/api/chat") and isinstance(body.get("format"), dict):
            from llm.providers.mock import example_from_schema

            schema = body["format"]
            if "cited_sources" in schema.get("properties", {}):
                answer = {"answer": "Critical alerts are picked up within 30 minutes [S1]. Blocking needs approval "
                                    "[S9].", "cited_sources": ["S1", "S9"], "insufficient_context": False}
            else:
                answer = example_from_schema(schema)
            return httpx.Response(200, json={"model": model, "message": {"content": json.dumps(answer)},
                                             "prompt_eval_count": 50, "eval_count": 20, "done_reason": "stop"})
        if request.url.path.endswith("/api/chat"):
            return httpx.Response(200, json={"model": model, "message": {"content": f"ollama says: {last}"},
                                             "prompt_eval_count": 7, "eval_count": 3, "done_reason": "stop"})
        if request.url.path.endswith("/api/tags"):
            return httpx.Response(200, json={"models": [{"name": "llama3.1:latest"}, {"name": "qwen3:8b"}]})
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(200, json={"model": model, "choices": [{"message": {"content": f"cloud: {last}"},
                                                                          "finish_reason": "stop"}],
                                             "usage": {"prompt_tokens": 5, "completion_tokens": 2}})
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "model-a"}]})
        raise httpx.ConnectError("blocked in tests", request=request)

    return httpx.MockTransport(handler)


@pytest.fixture(scope="session")
def app(seeded_db):  # type: ignore[no-untyped-def]
    from app.main import create_app

    application = create_app()
    application.state.llm_manager.transport_factory = fake_llm_transport
    return application


@pytest.fixture(scope="session")
def anon_client(app):  # type: ignore[no-untyped-def]
    """Unauthenticated client (named separately so modules can override `client`)."""
    from fastapi.testclient import TestClient

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(scope="session")
def client(anon_client):  # type: ignore[no-untyped-def]
    return anon_client


@pytest.fixture(scope="session")
def role_users(seeded_db):  # type: ignore[no-untyped-def]
    """One active user per role: {role: {"id", "username", "password"}}. Do not mutate these users."""
    from auth.passwords import PasswordService
    from database.session import get_session_factory
    from models.enums import RoleName
    from schemas.auth import UserCreate
    from services.user_service import UserService

    from app.config import get_settings

    users: dict[str, dict[str, str]] = {}
    session = get_session_factory()()
    try:
        service = UserService(session, get_settings(), PasswordService())
        for role in RoleName:
            username = f"t-{role.value.lower().replace('_', '-')}"
            created = service.create_user(
                None, UserCreate(username=username, email=f"{username}@example.com", password=TEST_PASSWORD,
                                 roles=[role])
            )
            users[role.value] = {"id": created.id, "username": username, "password": TEST_PASSWORD}
        session.commit()
    finally:
        session.close()
    return users


def login(client, username: str, password: str) -> dict[str, str]:  # type: ignore[no-untyped-def]
    response = client.post("/api/v1/auth/token", data={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture(scope="session")
def role_tokens(anon_client, role_users):  # type: ignore[no-untyped-def]
    return {role: login(anon_client, u["username"], u["password"]) for role, u in role_users.items()}


@pytest.fixture(scope="session")
def client_as(app, role_tokens):  # type: ignore[no-untyped-def]
    """Factory: client_as("FRAUD_ANALYST") -> TestClient sending that role's bearer token."""
    from fastapi.testclient import TestClient

    clients: dict[str, TestClient] = {}

    def factory(role: str) -> TestClient:
        if role not in clients:
            clients[role] = TestClient(
                app, headers={"Authorization": f"Bearer {role_tokens[role]['access_token']}"}
            )
        return clients[role]

    yield factory
    for c in clients.values():
        c.close()


@pytest.fixture
def make_user(seeded_db):  # type: ignore[no-untyped-def]
    """Create a throwaway user for tests that change passwords, roles or lock accounts."""
    import uuid

    from auth.passwords import PasswordService
    from database.session import get_session_factory
    from models.enums import RoleName
    from schemas.auth import UserCreate
    from services.user_service import UserService

    from app.config import get_settings

    def factory(*roles: RoleName) -> dict[str, str]:
        username = f"u-{uuid.uuid4().hex[:10]}"
        session = get_session_factory()()
        try:
            created = UserService(session, get_settings(), PasswordService()).create_user(
                None, UserCreate(username=username, email=f"{username}@example.com", password=TEST_PASSWORD,
                                 roles=list(roles) or [RoleName.FRAUD_ANALYST])
            )
            session.commit()
        finally:
            session.close()
        return {"id": created.id, "username": username, "password": TEST_PASSWORD}

    return factory


@pytest.fixture(scope="session")
def trained(app, seeded_db):  # type: ignore[no-untyped-def]
    """Train on the seeded test data and re-score everything once (shared by risk and agent tests)."""
    from app.config import get_settings
    from database.session import get_session_factory
    from services.risk_service import RiskService

    session = get_session_factory()()
    try:
        service = RiskService(session, get_settings(), app.state.model_registry)
        record = service.train()
        summary = service.rescore_all()
        session.commit()
        return {"version": record.version, "summary": summary, "metrics": record.metrics}
    finally:
        session.close()


@pytest.fixture(scope="session")
def policies(app, trained):  # type: ignore[no-untyped-def]
    """A few approved policy documents (hash embeddings) so the RAG-using agents have sources.
    Session-wide and defined here so the agent and approval tests share one upload."""
    from app.config import get_settings
    from database.session import get_session_factory
    from models.enums import DocumentCategory
    from services.knowledge_service import KnowledgeService

    texts = {
        ("Agent test: transfer investigation steps", DocumentCategory.FRAUD_PROCEDURE):
            "Large transfer to a new payee: contact the customer, review payee creation, check failed logins.",
        ("Agent test: mule playbook", DocumentCategory.PLAYBOOK):
            "Mule accounts forward money to a collector; shared device across customers is a strong signal.",
        ("Agent test: compliance escalation", DocumentCategory.COMPLIANCE):
            "Escalate to compliance when money laundering is suspected or the amount exceeds 10,000.",
    }
    session = get_session_factory()()
    try:
        service = KnowledgeService(session, get_settings(), app.state.knowledge_index)
        for (title, category), text in texts.items():
            v = service.upload(None, filename=f"{title[:20]}.md", data=text.encode(), title=title, category=category)
            service.approve(None, v.id)
        session.commit()
    finally:
        session.close()

"""Phase 9 unit checks: client IP behind proxies, body limit, headers, settings, shared rate limiter."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from app.config import Settings
from models.system import RateLimitCounter
from security.http import BodySizeLimitMiddleware, resolve_client_ip, security_headers
from security.rate_limit import DatabaseRateLimiter

PROXY = ["10.0.0.0/8"]


@pytest.mark.parametrize(("peer", "xff", "trusted", "expected"), [
    ("203.0.113.5", "1.2.3.4", [], "203.0.113.5"),                       # no proxies configured: header ignored
    ("203.0.113.5", "1.2.3.4", PROXY, "203.0.113.5"),                    # peer is not a trusted proxy
    ("10.0.0.2", "1.2.3.4", PROXY, "1.2.3.4"),
    ("10.0.0.2", "6.6.6.6, 1.2.3.4, 10.0.0.9", PROXY, "1.2.3.4"),       # right-most untrusted hop wins
    ("10.0.0.2", "not-an-ip", PROXY, "10.0.0.2"),                        # garbage: keep the proxy address
    ("10.0.0.2", None, PROXY, "10.0.0.2"),
    ("testclient", "1.2.3.4", ["testclient"], "1.2.3.4"),               # host names compared literally
])
def test_client_ip_only_trusts_forwarded_for_from_known_proxies(peer, xff, trusted, expected) -> None:  # type: ignore[no-untyped-def]
    assert resolve_client_ip(peer, xff, trusted) == expected


def test_security_headers() -> None:
    api = security_headers("/api/v1/alerts", production=False)
    assert api["Content-Security-Policy"] == "default-src 'none'; frame-ancestors 'none'"
    assert api["Cache-Control"] == "no-store" and "Strict-Transport-Security" not in api
    assert "Content-Security-Policy" not in security_headers("/docs", production=False)  # Swagger UI needs scripts
    assert "max-age=" in security_headers("/health", production=True)["Strict-Transport-Security"]


def _limited_app() -> TestClient:
    async def echo(request: Request) -> JSONResponse:
        return JSONResponse({"bytes": len(await request.body())})

    # Mounted as app middleware (inside Starlette's error handling), exactly like app/main.py does.
    app = Starlette(routes=[Route("/small", echo, methods=["POST"]), Route("/upload/x", echo, methods=["POST"])],
                    middleware=[Middleware(BodySizeLimitMiddleware, default_limit=1024,
                                           large_paths={"/upload": 4096})])
    return TestClient(app)


def test_body_limit_by_length_and_by_stream() -> None:
    c = _limited_app()
    assert c.post("/small", content=b"x" * 1000).json() == {"bytes": 1000}
    big = c.post("/small", content=b"x" * 2000)
    assert big.status_code == 413 and "limit 1 KB" in big.json()["detail"]
    assert c.post("/upload/x", content=b"x" * 3000).status_code == 200  # larger limit for uploads
    assert c.post("/upload/x", content=b"x" * 5000).status_code == 413

    def chunks():  # type: ignore[no-untyped-def]
        for _ in range(4):
            yield b"x" * 600  # no Content-Length: counted while streaming

    assert c.post("/small", content=chunks()).status_code == 413


def _settings(**kw):  # type: ignore[no-untyped-def]
    return Settings(_env_file=None, **kw)


def test_settings_refuse_unsafe_values() -> None:
    with pytest.raises(ValidationError, match="'\\*' is not allowed"):
        _settings(cors_origins=["*"])
    prod = {"environment": "production", "jwt_secret_key": "k" * 40, "log_json": True}  # tests set LOG_JSON=false
    _settings(**prod)  # baseline is valid
    for change, fragment in (({"approval_four_eyes": False}, "FOUR_EYES"),
                             ({"llm_timeout_override_seconds": 600}, "development settings"),
                             ({"log_json": False}, "LOG_JSON")):
        with pytest.raises(ValidationError, match=fragment):
            _settings(**(prod | change))


def _limiter_pair(clock):  # type: ignore[no-untyped-def]
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=__import__("sqlalchemy.pool", fromlist=["StaticPool"]).StaticPool)
    RateLimitCounter.__table__.create(engine)
    factory = sessionmaker(bind=engine)
    return (DatabaseRateLimiter(3, 60, session_factory=factory, clock=clock),
            DatabaseRateLimiter(3, 60, session_factory=factory, clock=clock), factory)


def test_database_limiter_is_shared_between_processes() -> None:
    now = [6000.0]  # start of a window
    a, b, factory = _limiter_pair(lambda: now[0])
    assert [a.hit("login:1.2.3.4").allowed for _ in range(2)] == [True, True]
    assert b.hit("login:1.2.3.4").allowed  # 3rd hit, other "process": still within the limit
    denied = a.hit("login:1.2.3.4")
    assert not denied.allowed and 1 <= denied.retry_after_seconds <= 61
    assert b.hit("login:5.6.7.8").allowed  # keys are independent
    now[0] += 90  # half-way through the next window: the previous window (4 hits, incl. the refused one) counts half
    assert b.hit("login:1.2.3.4").allowed  # 4 * 0.5 + 1 = 3, not above the limit
    assert not b.hit("login:1.2.3.4").allowed  # 4 * 0.5 + 2 = 4 > 3
    now[0] += 120
    assert a.hit("login:1.2.3.4").allowed  # old windows no longer count
    a.reset("login:1.2.3.4")
    with factory() as s:
        assert not s.query(RateLimitCounter).filter_by(key="login:1.2.3.4").count()


def test_large_unapproved_draft_cannot_starve_search(tmp_path, monkeypatch) -> None:
    """Regression: in the full suite, after a 1,251-chunk draft upload, Chroma's filtered HNSW query
    returned 0 hits although an approved chunk existed (HNSW is non-deterministic, so it does not fail
    every time in isolation). The fix ranks the readable set exactly, so HNSW is not consulted at all."""
    from rag.embeddings import HashEmbedder
    from rag.store import VectorStore, role_flags

    emb = HashEmbedder()
    store = VectorStore(tmp_path / "chroma", emb.identifier)
    draft = ["word " * 240 + str(i) for i in range(1250)]
    store.upsert([f"d{i}" for i in range(1250)], emb.embed(draft), draft,
                 [{"approved": False, "is_current": True, **role_flags(["ADMIN"])}] * 1250)
    good = "Weekend cover rota for analysts"
    store.upsert(["g1"], emb.embed([good]), [good], [{"approved": True, "is_current": True, **role_flags(["ADMIN"])}])
    q = emb.embed(["weekend cover rota"])[0]

    def no_hnsw(*a, **k):  # type: ignore[no-untyped-def]
        raise AssertionError("approximate index used for a small readable set")

    monkeypatch.setattr(store._collection, "query", no_hnsw)
    hits = store.query(q, roles=["ADMIN"], categories=None, n=4)
    assert [h.chunk_id for h in hits] == ["g1"] and hits[0].similarity > 0.3
    assert store.query(q, roles=["READ_ONLY"], categories=None, n=4) == []  # role filter still applies
    monkeypatch.undo()
    store.exact_search_max = 0  # above the threshold the approximate path is used; filters still hold
    assert all(h.metadata["approved"] for h in store.query(q, roles=["ADMIN"], categories=None, n=4))

"""Phase 9 security regression and reliability checks against the real app."""

from __future__ import annotations

import re
import threading
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import get_settings
from database.session import get_session_factory
from models.auth import RefreshToken
from models.enums import AgentExecutionStatus
from models.fraud import AgentExecution, FraudAlert, Investigation
from models.system import AuditLog

pytestmark = pytest.mark.integration

PUBLIC = {("GET", "/health"), ("GET", "/health/ready"), ("POST", "/api/v1/auth/token"),
          ("POST", "/api/v1/auth/refresh")}
# Session-changing endpoints are not swept with the shared role tokens.
SKIP_SWEEP = {("POST", "/api/v1/auth/logout"), ("POST", "/api/v1/auth/change-password")}
# The only data a READ_ONLY user may receive.
READ_ONLY_OK = {("GET", "/api/v1/auth/me"), ("GET", "/api/v1/data/summary"),
                ("GET", "/api/v1/data/transaction-stats"), ("GET", "/api/v1/data/risk-summary")}
PLACEHOLDERS = {"ring_id": "RING-00000000", "customer_id": "CUST-000001", "transaction_id": "TXN-00000001",
                "name": "mock", "scope": "default"}


def operations(app) -> list[tuple[str, str]]:  # type: ignore[no-untyped-def]
    ops = []
    for path, item in app.openapi()["paths"].items():
        concrete = re.sub(r"\{(\w+)\}", lambda m: PLACEHOLDERS.get(m.group(1), str(uuid.UUID(int=0))), path)
        ops += [(method.upper(), concrete, path) for method in item if method in ("get", "post", "put", "patch",
                                                                                   "delete")]
    return ops


def call(client, method: str, path: str):  # type: ignore[no-untyped-def]
    kwargs = {} if method in ("GET", "DELETE") else {"json": {}}
    return client.request(method, path, **kwargs)


def test_every_route_requires_authentication(app, client) -> None:  # type: ignore[no-untyped-def]
    ops = operations(app)
    assert len(ops) > 60  # the inventory really covers the API
    leaks = []
    for method, path, template in ops:
        if (method, template) in PUBLIC:
            continue
        r = call(client, method, path)
        if r.status_code != 401:
            leaks.append((method, template, r.status_code))
    assert leaks == [], f"routes reachable without a token: {leaks}"


def test_read_only_role_gets_no_data_outside_its_dashboard(app, client_as) -> None:  # type: ignore[no-untyped-def]
    viewer = client_as("READ_ONLY")
    problems = []
    for method, path, template in operations(app):
        if (method, template) in PUBLIC | SKIP_SWEEP:
            continue
        r = call(viewer, method, path)
        allowed = (method, template) in READ_ONLY_OK
        if r.status_code >= 500 or (r.is_success and not allowed) or (allowed and not r.is_success):
            problems.append((method, template, r.status_code))
    assert problems == [], problems


def test_security_headers_on_success_and_error_responses(client, client_as) -> None:  # type: ignore[no-untyped-def]
    for r in (client.get("/api/v1/alerts"), client_as("FRAUD_ANALYST").get("/api/v1/alerts"),
              client.get("/health")):
        assert r.headers["content-security-policy"] == "default-src 'none'; frame-ancestors 'none'"
        assert r.headers["cache-control"] == "no-store" and r.headers["x-frame-options"] == "DENY"
        assert r.headers["x-content-type-options"] == "nosniff" and "camera=()" in r.headers["permissions-policy"]
    docs = client.get("/docs")
    assert docs.status_code == 200 and "content-security-policy" not in docs.headers
    assert len(client.get("/health", headers={"X-Request-ID": "x" * 500}).headers["x-request-id"]) == 64


def test_oversized_bodies_are_refused_before_parsing(client, client_as) -> None:  # type: ignore[no-untyped-def]
    big = client.post("/api/v1/auth/token", data={"username": "u", "password": "x" * (1100 * 1024)})
    assert big.status_code == 413 and "too large" in big.json()["detail"]
    # Document uploads have their own, larger limit (RAG_MAX_UPLOAD_MB): 1.5 MB is not refused by size.
    upload = client_as("ADMIN").post("/api/v1/knowledge/documents",
                                     files={"file": ("big.md", b"# Big\n" + b"word " * 300_000, "text/markdown")},
                                     data={"title": f"Big file {uuid.uuid4().hex[:6]}", "category": "PLAYBOOK"})
    assert upload.status_code != 413, upload.text


def _app(**overrides):  # type: ignore[no-untyped-def]
    from app.main import create_app

    return create_app(get_settings().model_copy(update=overrides))


def test_forwarded_for_is_used_only_from_trusted_proxies(seeded_db) -> None:  # type: ignore[no-untyped-def]
    # TestClient's peer address is "testclient".
    with TestClient(_app(login_rate_limit_per_minute=2, trusted_proxies=["testclient"])) as proxied:
        def attempt(ip: str) -> int:
            return proxied.post("/api/v1/auth/token", data={"username": "nobody", "password": "x"},
                                headers={"X-Forwarded-For": ip}).status_code

        assert [attempt("198.51.100.1") for _ in range(3)] == [401, 401, 429]
        assert attempt("198.51.100.2") == 401  # another client behind the same proxy has its own limit
    with TestClient(_app(login_rate_limit_per_minute=2)) as direct:  # no trusted proxies: header ignored
        codes = [direct.post("/api/v1/auth/token", data={"username": "nobody", "password": "x"},
                             headers={"X-Forwarded-For": f"198.51.100.{i}"}).status_code for i in range(10, 13)]
        assert codes == [401, 401, 429]  # spoofing the header does not reset the limit
    s = get_session_factory()()
    try:
        ips = {r.ip_address for r in s.scalars(select(AuditLog).where(AuditLog.action == "LOGIN_RATE_LIMITED"))}
        assert "198.51.100.1" in ips  # the audit log records the real client, not the proxy
    finally:
        s.close()


def test_database_rate_limit_is_shared_between_api_processes(seeded_db) -> None:  # type: ignore[no-untyped-def]
    ip = f"203.0.113.{uuid.uuid4().int % 200 + 1}"
    settings = {"login_rate_limit_per_minute": 2, "rate_limit_store": "database", "trusted_proxies": ["testclient"]}
    with TestClient(_app(**settings)) as first, TestClient(_app(**settings)) as second:
        def attempt(c) -> int:  # type: ignore[no-untyped-def]
            return c.post("/api/v1/auth/token", data={"username": "nobody", "password": "x"},
                          headers={"X-Forwarded-For": ip}).status_code

        assert [attempt(first), attempt(second), attempt(first)] == [401, 401, 429]
        assert attempt(second) == 429


def test_startup_recovers_interrupted_runs_and_cleans_tokens(seeded_db, role_users) -> None:  # type: ignore[no-untyped-def]
    from models.banking import Transaction
    from models.enums import RiskCategory

    s = get_session_factory()()
    try:
        txn = s.scalars(select(Transaction).where(Transaction.id.not_in(select(FraudAlert.transaction_id)))).first()
        alert = FraudAlert(transaction_id=txn.id, risk_score=85.0, risk_category=RiskCategory.CRITICAL,
                           risk_factors=[], triggered_rules=[])
        s.add(alert)
        s.flush()
        inv = Investigation(case_number=f"INV-T-{uuid.uuid4().hex[:6]}", alert_id=alert.id, summary="", report={},
                            state={}, analyst_notes=[], run_status="RUNNING", run_count=1,
                            run_started_at=datetime.now(UTC) - timedelta(minutes=3))
        s.add(inv)
        s.flush()
        s.add(AgentExecution(investigation_id=inv.id, agent_name="investigation", status=AgentExecutionStatus.RUNNING,
                             run_number=1, attempt=1, started_at=datetime.now(UTC)))
        old = RefreshToken(user_id=role_users["READ_ONLY"]["id"], token_hash=uuid.uuid4().hex, family_id="f-old",
                           issued_at=datetime.now(UTC) - timedelta(days=40),
                           expires_at=datetime.now(UTC) - timedelta(days=30))
        s.add(old)
        s.commit()
        inv_id, old_id = inv.id, old.id
    finally:
        s.close()

    with TestClient(_app()) as c:  # entering runs the lifespan startup
        assert c.get("/health").status_code == 200
    s = get_session_factory()()
    try:
        inv = s.get(Investigation, inv_id)
        assert inv.run_status == "FAILED" and "Interrupted" in inv.run_error and inv.run_finished_at
        assert {e.status for e in s.scalars(select(AgentExecution).where(AgentExecution.investigation_id == inv_id))} \
            == {AgentExecutionStatus.FAILED}
        assert s.get(RefreshToken, old_id) is None
        assert s.scalar(select(AuditLog).where(AuditLog.action == "INVESTIGATION_RUN_INTERRUPTED",
                                               AuditLog.entity_id == inv_id))
    finally:
        s.close()


def test_readiness_reports_components(client) -> None:  # type: ignore[no-untyped-def]
    r = client.get("/health/ready")
    body = r.json()
    assert r.status_code == 200 and body["status"] == "ready"
    assert body["checks"]["database"] == "ok" and body["checks"]["schema"] == "ok"
    assert set(body["checks"]) >= {"data", "fraud_model", "knowledge", "llm"}
    assert "http" not in str(body)  # no URLs or internal addresses


def test_concurrent_writers_do_not_hit_database_locked(seeded_db) -> None:  # type: ignore[no-untyped-def]
    from security.audit import AuditService

    errors: list[Exception] = []

    def writer(n: int) -> None:
        for i in range(25):
            s = get_session_factory()()
            try:
                AuditService(s).record("CONCURRENCY_TEST", actor_type="SYSTEM", details={"writer": n, "i": i})
                s.commit()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                s.close()

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    s = get_session_factory()()
    try:
        assert len(s.scalars(select(AuditLog).where(AuditLog.action == "CONCURRENCY_TEST")).all()) == 100
    finally:
        s.close()


def test_backup_command_creates_a_consistent_copy(seeded_db, tmp_path, capsys) -> None:  # type: ignore[no-untyped-def]
    import json
    import sqlite3

    from app import cli

    assert cli.main(["backup-db", "--dir", str(tmp_path)]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["integrity"] == "ok"
    conn = sqlite3.connect(first["backup"])
    try:
        assert conn.execute("select count(*) from transactions").fetchone()[0] > 0
    finally:
        conn.close()
    (tmp_path / "backup_19990101_000000.db").write_bytes(b"old")
    (tmp_path / "fraud_platform_before_0007.db").write_bytes(b"manual")
    assert cli.main(["backup-db", "--dir", str(tmp_path), "--keep", "1"]) == 0
    second = json.loads(capsys.readouterr().out)
    assert len(list(tmp_path.glob("backup_*.db"))) == 1 and "backup_19990101_000000.db" in second["removed"]
    assert (tmp_path / "fraud_platform_before_0007.db").exists()  # manual copies are never pruned


def test_cleanup_command(seeded_db, capsys) -> None:  # type: ignore[no-untyped-def]
    import json

    from app import cli

    assert cli.main(["cleanup-tokens"]) == 0
    assert set(json.loads(capsys.readouterr().out)) == {"refresh_tokens_deleted", "revoked_access_tokens_deleted",
                                                         "rate_limit_windows_deleted"}

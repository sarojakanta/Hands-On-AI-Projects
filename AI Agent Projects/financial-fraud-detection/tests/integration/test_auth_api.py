from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import get_settings
from auth.tokens import TokenService
from database.session import get_session_factory
from models.auth import RefreshToken, User
from models.system import AuditLog
from tests.conftest import TEST_JWT_SECRET, TEST_PASSWORD, login

pytestmark = pytest.mark.integration
ME = "/api/v1/auth/me"


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def audit_actions(user_id: str) -> list[str]:
    session = get_session_factory()()
    try:
        rows = session.scalars(select(AuditLog).where(AuditLog.entity_id == user_id).order_by(AuditLog.occurred_at))
        return [r.action for r in rows]
    finally:
        session.close()


def set_user(user_id: str, **values) -> None:  # type: ignore[no-untyped-def]
    session = get_session_factory()()
    try:
        user = session.get(User, user_id)
        for k, v in values.items():
            setattr(user, k, v)
        session.commit()
    finally:
        session.close()


# ------------------------------------------------------------------- login
def test_login_returns_tokens_and_me(client, make_user) -> None:  # type: ignore[no-untyped-def]
    user = make_user()
    response = client.post("/api/v1/auth/token", data={"username": user["username"], "password": TEST_PASSWORD})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["token_type"] == "bearer" and body["expires_in"] == 15 * 60
    me = client.get(ME, headers=bearer(body["access_token"])).json()
    assert me["username"] == user["username"] and me["roles"] == ["FRAUD_ANALYST"]
    assert "transactions:read" in me["permissions"]
    assert "LOGIN_SUCCESS" in audit_actions(user["id"])


def test_username_is_case_insensitive(client, make_user) -> None:  # type: ignore[no-untyped-def]
    user = make_user()
    login(client, user["username"].upper(), TEST_PASSWORD)


def test_wrong_password_and_unknown_user_look_identical(client, make_user) -> None:  # type: ignore[no-untyped-def]
    user = make_user()
    wrong = client.post("/api/v1/auth/token", data={"username": user["username"], "password": "Wrong-Passw0rd!"})
    unknown = client.post("/api/v1/auth/token", data={"username": "nobody-here", "password": "Wrong-Passw0rd!"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()
    assert wrong.headers["www-authenticate"] == "Bearer"


def test_account_locks_after_max_failures_and_unlocks_after_expiry(client, make_user) -> None:  # type: ignore[no-untyped-def]
    user = make_user()
    attempts = get_settings().max_failed_logins
    for _ in range(attempts):
        assert client.post("/api/v1/auth/token",
                           data={"username": user["username"], "password": "Wrong-Passw0rd!"}).status_code == 401
    # Correct password is refused while locked, with the same generic response.
    locked = client.post("/api/v1/auth/token", data={"username": user["username"], "password": TEST_PASSWORD})
    assert locked.status_code == 401
    actions = audit_actions(user["id"])
    assert actions.count("LOGIN_FAILED") == attempts and "ACCOUNT_LOCKED" in actions and "LOGIN_LOCKED" in actions

    set_user(user["id"], locked_until=datetime.now(UTC) - timedelta(seconds=1))  # lock expired
    login(client, user["username"], TEST_PASSWORD)


def test_successful_login_resets_failure_counter(client, make_user) -> None:  # type: ignore[no-untyped-def]
    user = make_user()
    for _ in range(get_settings().max_failed_logins - 1):
        client.post("/api/v1/auth/token", data={"username": user["username"], "password": "Wrong-Passw0rd!"})
    login(client, user["username"], TEST_PASSWORD)
    client.post("/api/v1/auth/token", data={"username": user["username"], "password": "Wrong-Passw0rd!"})
    login(client, user["username"], TEST_PASSWORD)  # still not locked


def test_inactive_user_cannot_login_or_use_tokens(client, make_user) -> None:  # type: ignore[no-untyped-def]
    user = make_user()
    tokens = login(client, user["username"], TEST_PASSWORD)
    set_user(user["id"], is_active=False)
    assert client.post("/api/v1/auth/token",
                       data={"username": user["username"], "password": TEST_PASSWORD}).status_code == 401
    assert client.get(ME, headers=bearer(tokens["access_token"])).status_code == 401


# ----------------------------------------------------------------- tokens
def test_missing_or_malformed_token_rejected(client) -> None:  # type: ignore[no-untyped-def]
    missing = client.get(ME)
    assert missing.status_code == 401 and missing.headers["www-authenticate"] == "Bearer"
    assert client.get(ME, headers={"Authorization": "Bearer not.a.jwt"}).status_code == 401
    assert client.get(ME, headers={"Authorization": "Basic dXNlcjpwYXNz"}).status_code == 401


def test_expired_token_rejected(client, role_users) -> None:  # type: ignore[no-untyped-def]
    s = get_settings()
    past = TokenService(TEST_JWT_SECRET, issuer=s.jwt_issuer, audience=s.jwt_audience,
                        access_ttl=timedelta(minutes=15), clock=lambda: datetime.now(UTC) - timedelta(hours=2))
    admin = role_users["ADMIN"]
    token, _ = past.create_access_token(user_id=admin["id"], username=admin["username"], roles=["ADMIN"], version=0)
    assert client.get(ME, headers=bearer(token)).status_code == 401


def test_forged_tokens_rejected(client, role_users) -> None:  # type: ignore[no-untyped-def]
    s = get_settings()
    admin = role_users["ADMIN"]
    claims = {"sub": admin["id"], "username": admin["username"], "roles": ["ADMIN"], "ver": 0, "jti": "x" * 36,
              "iat": int(datetime.now(UTC).timestamp()), "exp": int(datetime.now(UTC).timestamp()) + 600,
              "iss": s.jwt_issuer, "aud": s.jwt_audience, "typ": "access"}
    for token in (
        jwt.encode(claims, "attacker-guessed-secret-" + "q" * 30, algorithm="HS256"),
        jwt.encode(claims, key=None, algorithm="none"),
    ):
        assert client.get(ME, headers=bearer(token)).status_code == 401


def test_roles_in_token_are_not_trusted(client, role_users) -> None:  # type: ignore[no-untyped-def]
    """A validly signed token claiming ADMIN for a READ_ONLY user still gets READ_ONLY permissions."""
    s = get_settings()
    viewer = role_users["READ_ONLY"]
    tokens = TokenService(TEST_JWT_SECRET, issuer=s.jwt_issuer, audience=s.jwt_audience,
                          access_ttl=timedelta(minutes=5))
    token, _ = tokens.create_access_token(user_id=viewer["id"], username=viewer["username"], roles=["ADMIN"], version=0)
    assert client.get("/api/v1/users", headers=bearer(token)).status_code == 403


def test_token_rejections_are_audited(client) -> None:  # type: ignore[no-untyped-def]
    client.get(ME, headers={"Authorization": "Bearer clearly.invalid.token"})
    session = get_session_factory()()
    try:
        rows = session.scalars(select(AuditLog).where(AuditLog.action == "TOKEN_REJECTED")).all()
        assert rows and all("clearly.invalid.token" not in json.dumps(r.details) for r in rows)
    finally:
        session.close()


# ---------------------------------------------------------------- refresh
def test_refresh_rotates_tokens(client, make_user) -> None:  # type: ignore[no-untyped-def]
    user = make_user()
    first = login(client, user["username"], TEST_PASSWORD)
    second = client.post("/api/v1/auth/refresh", json={"refresh_token": first["refresh_token"]})
    assert second.status_code == 200
    pair = second.json()
    assert pair["refresh_token"] != first["refresh_token"]
    assert client.get(ME, headers=bearer(pair["access_token"])).status_code == 200


def test_refresh_token_reuse_revokes_whole_session(client, make_user) -> None:  # type: ignore[no-untyped-def]
    user = make_user()
    first = login(client, user["username"], TEST_PASSWORD)
    second = client.post("/api/v1/auth/refresh", json={"refresh_token": first["refresh_token"]}).json()

    # Attacker replays the already-rotated token.
    replay = client.post("/api/v1/auth/refresh", json={"refresh_token": first["refresh_token"]})
    assert replay.status_code == 401
    # The legitimate (newest) tokens are now dead too.
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": second["refresh_token"]}).status_code == 401
    assert client.get(ME, headers=bearer(second["access_token"])).status_code == 401
    assert "TOKEN_REUSE_DETECTED" in audit_actions(user["id"])


def test_refresh_tokens_stored_only_as_hashes(client, make_user) -> None:  # type: ignore[no-untyped-def]
    user = make_user()
    raw = login(client, user["username"], TEST_PASSWORD)["refresh_token"]
    session = get_session_factory()()
    try:
        rows = session.scalars(select(RefreshToken).where(RefreshToken.user_id == user["id"])).all()
        assert rows and all(r.token_hash != raw and len(r.token_hash) == 64 for r in rows)
    finally:
        session.close()


def test_unknown_or_expired_refresh_token_rejected(client, make_user) -> None:  # type: ignore[no-untyped-def]
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": "x" * 40}).status_code == 401
    user = make_user()
    raw = login(client, user["username"], TEST_PASSWORD)["refresh_token"]
    session = get_session_factory()()
    try:
        for row in session.scalars(select(RefreshToken).where(RefreshToken.user_id == user["id"])):
            row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        session.commit()
    finally:
        session.close()
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": raw}).status_code == 401


# ----------------------------------------------------------------- logout
def test_logout_revokes_access_and_refresh_tokens(client, make_user) -> None:  # type: ignore[no-untyped-def]
    user = make_user()
    tokens = login(client, user["username"], TEST_PASSWORD)
    response = client.post("/api/v1/auth/logout", headers=bearer(tokens["access_token"]),
                           json={"refresh_token": tokens["refresh_token"]})
    assert response.status_code == 204
    assert client.get(ME, headers=bearer(tokens["access_token"])).status_code == 401
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 401
    assert "LOGOUT" in audit_actions(user["id"])


def test_logout_requires_authentication(client) -> None:  # type: ignore[no-untyped-def]
    assert client.post("/api/v1/auth/logout").status_code == 401


# --------------------------------------------------------- change password
def test_change_password_ends_all_sessions(client, make_user) -> None:  # type: ignore[no-untyped-def]
    user = make_user()
    session_a = login(client, user["username"], TEST_PASSWORD)
    session_b = login(client, user["username"], TEST_PASSWORD)
    new_password = "N3w-Even-Better-Pass!"
    response = client.post("/api/v1/auth/change-password", headers=bearer(session_a["access_token"]),
                           json={"current_password": TEST_PASSWORD, "new_password": new_password})
    assert response.status_code == 204
    for s in (session_a, session_b):
        assert client.get(ME, headers=bearer(s["access_token"])).status_code == 401
        assert client.post("/api/v1/auth/refresh", json={"refresh_token": s["refresh_token"]}).status_code == 401
    assert client.post("/api/v1/auth/token",
                       data={"username": user["username"], "password": TEST_PASSWORD}).status_code == 401
    login(client, user["username"], new_password)


def test_change_password_validation(client, make_user) -> None:  # type: ignore[no-untyped-def]
    user = make_user()
    headers = bearer(login(client, user["username"], TEST_PASSWORD)["access_token"])
    wrong = client.post("/api/v1/auth/change-password", headers=headers,
                        json={"current_password": "Not-The-Passw0rd", "new_password": "N3w-Even-Better-Pass!"})
    assert wrong.status_code == 400
    weak = client.post("/api/v1/auth/change-password", headers=headers,
                       json={"current_password": TEST_PASSWORD, "new_password": "weakpass"})
    assert weak.status_code == 422 and "weakpass" not in weak.text
    same = client.post("/api/v1/auth/change-password", headers=headers,
                       json={"current_password": TEST_PASSWORD, "new_password": TEST_PASSWORD})
    assert same.status_code == 400


# ---------------------------------------------------------- rate limiting
def _limited_app(**overrides):  # type: ignore[no-untyped-def]
    from app.main import create_app

    return create_app(get_settings().model_copy(update=overrides))


def test_login_rate_limit_per_ip(seeded_db) -> None:  # type: ignore[no-untyped-def]
    with TestClient(_limited_app(login_rate_limit_per_minute=3)) as limited:
        codes = [limited.post("/api/v1/auth/token", data={"username": "nobody", "password": "x"}).status_code
                 for _ in range(4)]
        assert codes == [401, 401, 401, 429]
        blocked = limited.post("/api/v1/auth/token", data={"username": "nobody", "password": "x"})
        assert blocked.status_code == 429 and int(blocked.headers["retry-after"]) >= 1


def test_global_api_rate_limit(seeded_db) -> None:  # type: ignore[no-untyped-def]
    with TestClient(_limited_app(api_rate_limit_per_minute=5)) as limited:
        codes = [limited.get(ME).status_code for _ in range(6)]
        assert codes[:5] == [401] * 5 and codes[5] == 429
        assert limited.get("/health").status_code == 200  # health checks are exempt


# ----------------------------------------------------- sensitive data leaks
def test_passwords_never_reach_logs_audit_or_responses(client, make_user, caplog) -> None:  # type: ignore[no-untyped-def]
    caplog.set_level(logging.DEBUG)
    user = make_user()
    secret_attempt = "Leak-Me-If-You-Can-123!"
    client.post("/api/v1/auth/token", data={"username": user["username"], "password": secret_attempt})
    tokens = login(client, user["username"], TEST_PASSWORD)
    bad = client.post("/api/v1/auth/change-password", headers=bearer(tokens["access_token"]),
                      json={"current_password": TEST_PASSWORD, "new_password": "short", "extra": secret_attempt})
    assert secret_attempt not in bad.text

    assert secret_attempt not in caplog.text and TEST_PASSWORD not in caplog.text
    assert tokens["access_token"] not in caplog.text and tokens["refresh_token"] not in caplog.text
    session = get_session_factory()()
    try:
        dump = json.dumps([r.details for r in session.scalars(select(AuditLog)).all()])
    finally:
        session.close()
    assert secret_attempt not in dump and TEST_PASSWORD not in dump and tokens["refresh_token"] not in dump


def test_security_headers_present(client) -> None:  # type: ignore[no-untyped-def]
    response = client.get("/health")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"


def test_docs_disabled_in_production(seeded_db) -> None:  # type: ignore[no-untyped-def]
    from app.config import Environment

    with TestClient(_limited_app(environment=Environment.PRODUCTION)) as prod:
        assert prod.get("/docs").status_code == 404
        assert prod.get("/openapi.json").status_code == 404


def test_production_requires_strong_jwt_secret() -> None:
    from pydantic import ValidationError

    from app.config import Settings

    with pytest.raises(ValidationError, match="JWT_SECRET_KEY"):
        Settings(environment="production", jwt_secret_key="", _env_file=None)
    with pytest.raises(ValidationError, match="32"):
        Settings(jwt_secret_key="short", _env_file=None)

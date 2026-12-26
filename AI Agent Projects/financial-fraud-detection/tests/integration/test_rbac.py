from __future__ import annotations

import pytest
from sqlalchemy import select

from database.session import get_session_factory
from models.enums import RoleName
from models.system import AuditLog
from tests.conftest import TEST_PASSWORD, login

pytestmark = pytest.mark.integration

ROLES = ["ADMIN", "FRAUD_ANALYST", "INVESTIGATOR", "READ_ONLY"]

# (method, path, {role: expected status}). Unauthenticated must always be 401.
MATRIX = [
    ("GET", "/api/v1/data/summary", {"ADMIN": 200, "FRAUD_ANALYST": 200, "INVESTIGATOR": 200, "READ_ONLY": 200}),
    ("GET", "/api/v1/data/transaction-stats", {"ADMIN": 200, "FRAUD_ANALYST": 200, "INVESTIGATOR": 200,
                                               "READ_ONLY": 200}),
    ("GET", "/api/v1/transactions", {"ADMIN": 200, "FRAUD_ANALYST": 200, "INVESTIGATOR": 403, "READ_ONLY": 403}),
    ("GET", "/api/v1/customers", {"ADMIN": 200, "FRAUD_ANALYST": 200, "INVESTIGATOR": 403, "READ_ONLY": 403}),
    ("GET", "/api/v1/customers/CUST-000001", {"ADMIN": 200, "FRAUD_ANALYST": 200, "INVESTIGATOR": 403,
                                              "READ_ONLY": 403}),
    ("GET", "/api/v1/users", {"ADMIN": 200, "FRAUD_ANALYST": 403, "INVESTIGATOR": 403, "READ_ONLY": 403}),
    ("GET", "/api/v1/roles", {"ADMIN": 200, "FRAUD_ANALYST": 403, "INVESTIGATOR": 403, "READ_ONLY": 403}),
    ("GET", "/api/v1/auth/me", {"ADMIN": 200, "FRAUD_ANALYST": 200, "INVESTIGATOR": 200, "READ_ONLY": 200}),
    ("GET", "/api/v1/data/risk-summary", {"ADMIN": 200, "FRAUD_ANALYST": 200, "INVESTIGATOR": 200, "READ_ONLY": 200}),
    ("GET", "/api/v1/alerts", {"ADMIN": 200, "FRAUD_ANALYST": 200, "INVESTIGATOR": 403, "READ_ONLY": 403}),
    ("GET", "/api/v1/risk/config", {"ADMIN": 200, "FRAUD_ANALYST": 200, "INVESTIGATOR": 403, "READ_ONLY": 403}),
    ("GET", "/api/v1/risk/rules", {"ADMIN": 200, "FRAUD_ANALYST": 200, "INVESTIGATOR": 403, "READ_ONLY": 403}),
    ("GET", "/api/v1/risk/models", {"ADMIN": 200, "FRAUD_ANALYST": 200, "INVESTIGATOR": 403, "READ_ONLY": 403}),
    ("GET", "/api/v1/customers/CUST-000001/behaviour", {"ADMIN": 200, "FRAUD_ANALYST": 200, "INVESTIGATOR": 403,
                                                        "READ_ONLY": 403}),
    ("GET", "/api/v1/transactions/TXN-00000001/risk", {"ADMIN": 200, "FRAUD_ANALYST": 200, "INVESTIGATOR": 403,
                                                       "READ_ONLY": 403}),
    ("GET", "/api/v1/knowledge/status", {"ADMIN": 200, "FRAUD_ANALYST": 200, "INVESTIGATOR": 200, "READ_ONLY": 403}),
    ("GET", "/api/v1/knowledge/documents", {"ADMIN": 200, "FRAUD_ANALYST": 403, "INVESTIGATOR": 403,
                                            "READ_ONLY": 403}),
]


@pytest.mark.parametrize(("method", "path", "expected"), MATRIX, ids=[m[1] for m in MATRIX])
def test_permission_matrix(client, client_as, method, path, expected) -> None:  # type: ignore[no-untyped-def]
    assert client.request(method, path).status_code == 401
    for role in ROLES:
        assert client_as(role).request(method, path).status_code == expected[role], role


def test_authentication_is_checked_before_input_validation(client) -> None:  # type: ignore[no-untyped-def]
    """Unauthenticated callers must not be able to probe parameter validation."""
    assert client.get("/api/v1/transactions", params={"limit": 999999}).status_code == 401


def test_access_denials_are_audited(client_as, role_users) -> None:  # type: ignore[no-untyped-def]
    client_as("READ_ONLY").get("/api/v1/users")
    session = get_session_factory()()
    try:
        rows = session.scalars(select(AuditLog).where(AuditLog.action == "ACCESS_DENIED",
                                                      AuditLog.actor_id == role_users["READ_ONLY"]["id"])).all()
    finally:
        session.close()
    assert rows and rows[-1].details["path"] == "/api/v1/users" and rows[-1].details["missing"] == ["users:manage"]


# ------------------------------------------------------- escalation attempts
def test_non_admin_cannot_create_users_or_grant_roles(client_as, role_users) -> None:  # type: ignore[no-untyped-def]
    payload = {"username": "sneaky", "email": "sneaky@example.com", "password": "Str0ng-Passw0rd!x", "roles": ["ADMIN"]}
    for role in ("FRAUD_ANALYST", "INVESTIGATOR", "READ_ONLY"):
        assert client_as(role).post("/api/v1/users", json=payload).status_code == 403
        own_id = role_users[role]["id"]
        assert client_as(role).patch(f"/api/v1/users/{own_id}", json={"roles": ["ADMIN"]}).status_code == 403


def test_unknown_fields_are_rejected(client_as, make_user) -> None:  # type: ignore[no-untyped-def]
    target = make_user()
    response = client_as("ADMIN").patch(f"/api/v1/users/{target['id']}", json={"is_superuser": True})
    assert response.status_code == 422


def test_invalid_role_name_rejected(client_as) -> None:  # type: ignore[no-untyped-def]
    payload = {"username": "rolebad", "email": "rolebad@example.com", "password": "Str0ng-Passw0rd!x",
               "roles": ["SUPER_ADMIN"]}
    assert client_as("ADMIN").post("/api/v1/users", json=payload).status_code == 422


def test_role_change_takes_effect_immediately_and_revokes_tokens(client, client_as, make_user) -> None:  # type: ignore[no-untyped-def]
    user = make_user(RoleName.READ_ONLY)
    old = login(client, user["username"], TEST_PASSWORD)
    headers = {"Authorization": f"Bearer {old['access_token']}"}
    assert client.get("/api/v1/transactions", headers=headers).status_code == 403

    assert client_as("ADMIN").patch(f"/api/v1/users/{user['id']}", json={"roles": ["FRAUD_ANALYST"]}).status_code == 200
    assert client.get("/api/v1/auth/me", headers=headers).status_code == 401  # old token superseded
    new = login(client, user["username"], TEST_PASSWORD)
    assert client.get("/api/v1/transactions",
                      headers={"Authorization": f"Bearer {new['access_token']}"}).status_code == 200


# ------------------------------------------------------------ user admin
def test_admin_creates_user_and_hash_is_never_returned(client, client_as) -> None:  # type: ignore[no-untyped-def]
    payload = {"username": "New.Analyst", "email": "new.analyst@example.com", "full_name": "New Analyst",
               "password": "Str0ng-Passw0rd!x", "roles": ["FRAUD_ANALYST"]}
    created = client_as("ADMIN").post("/api/v1/users", json=payload)
    assert created.status_code == 201
    body = created.json()
    assert body["username"] == "new.analyst" and body["roles"] == ["FRAUD_ANALYST"]
    assert "password" not in created.text and "argon2" not in created.text
    listing = client_as("ADMIN").get("/api/v1/users").text
    assert "argon2" not in listing and "password_hash" not in listing
    login(client, "new.analyst", "Str0ng-Passw0rd!x")


def test_duplicate_username_or_email_conflicts(client_as, role_users) -> None:  # type: ignore[no-untyped-def]
    admin = client_as("ADMIN")
    dup_name = {"username": role_users["READ_ONLY"]["username"], "email": "unique1@example.com",
                "password": "Str0ng-Passw0rd!x", "roles": ["READ_ONLY"]}
    dup_mail = {"username": "unique-name", "email": f"{role_users['READ_ONLY']['username']}@example.com",
                "password": "Str0ng-Passw0rd!x", "roles": ["READ_ONLY"]}
    assert admin.post("/api/v1/users", json=dup_name).status_code == 409
    assert admin.post("/api/v1/users", json=dup_mail).status_code == 409


@pytest.mark.parametrize(
    "overrides",
    [{"username": "ab"}, {"username": "has space"}, {"username": "x" * 65}, {"email": "not-an-email"},
     {"roles": []}, {"password": "weakpass"}],
)
def test_create_user_validation(client_as, overrides) -> None:  # type: ignore[no-untyped-def]
    payload = {"username": "valid-user", "email": "valid-user@example.com", "password": "Str0ng-Passw0rd!x",
               "roles": ["READ_ONLY"]} | overrides
    response = client_as("ADMIN").post("/api/v1/users", json=payload)
    assert response.status_code == 422
    assert "weakpass" not in response.text and "Str0ng-Passw0rd!x" not in response.text


def test_admin_cannot_lock_themselves_out(client_as, role_users) -> None:  # type: ignore[no-untyped-def]
    admin_id = role_users["ADMIN"]["id"]
    admin = client_as("ADMIN")
    assert admin.patch(f"/api/v1/users/{admin_id}", json={"is_active": False}).status_code == 400
    assert admin.patch(f"/api/v1/users/{admin_id}", json={"roles": ["READ_ONLY"]}).status_code == 400
    assert admin.get("/api/v1/auth/me").status_code == 200


def test_admin_can_demote_another_admin_while_one_remains(client, make_user) -> None:  # type: ignore[no-untyped-def]
    acting, target = make_user(RoleName.ADMIN), make_user(RoleName.ADMIN)
    headers = {"Authorization": f"Bearer {login(client, acting['username'], TEST_PASSWORD)['access_token']}"}
    response = client.patch(f"/api/v1/users/{target['id']}", json={"roles": ["READ_ONLY"]}, headers=headers)
    assert response.status_code == 200 and response.json()["roles"] == ["READ_ONLY"]


def test_last_admin_rule_in_service(db_session) -> None:  # type: ignore[no-untyped-def]
    """Service-level check with a fresh database state: the only admin cannot be demoted by anyone."""
    from app.config import get_settings
    from auth.passwords import PasswordService
    from schemas.auth import UserCreate, UserUpdate
    from security.principal import Principal
    from services.errors import BusinessRuleError
    from services.user_service import UserService

    service = UserService(db_session, get_settings(), PasswordService())
    # Deactivate all existing admins inside this (rolled back) transaction except one new admin.
    only = service.create_user(None, UserCreate(username="solo-admin", email="solo-admin@example.com",
                                                password="Str0ng-Passw0rd!x", roles=[RoleName.ADMIN]))
    for user in service.users.list_ordered(500, 0):
        if user.id != only.id and "ADMIN" in user.role_names:
            user.is_active = False
    db_session.flush()
    other_actor = Principal("someone-else", "someone", frozenset({"ADMIN"}), frozenset({"users:manage"}))
    with pytest.raises(BusinessRuleError, match="At least one active ADMIN"):
        service.update_user(other_actor, only.id, UserUpdate(roles=[RoleName.READ_ONLY]))
    with pytest.raises(BusinessRuleError, match="At least one active ADMIN"):
        service.update_user(other_actor, only.id, UserUpdate(is_active=False))


def test_admin_unlock_reset_and_revoke(client, client_as, make_user) -> None:  # type: ignore[no-untyped-def]
    from app.config import get_settings

    admin = client_as("ADMIN")
    user = make_user()
    for _ in range(get_settings().max_failed_logins):
        client.post("/api/v1/auth/token", data={"username": user["username"], "password": "Wrong-Passw0rd!"})
    assert admin.get(f"/api/v1/users/{user['id']}").json()["locked_until"] is not None
    assert admin.post(f"/api/v1/users/{user['id']}/unlock").json()["locked_until"] is None
    tokens = login(client, user["username"], TEST_PASSWORD)

    assert admin.post(f"/api/v1/users/{user['id']}/revoke-sessions").status_code == 204
    assert client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {tokens['access_token']}"}).status_code == 401

    assert admin.post(f"/api/v1/users/{user['id']}/reset-password",
                      json={"new_password": "Res3t-By-Admin-Now!"}).status_code == 204
    login(client, user["username"], "Res3t-By-Admin-Now!")


def test_user_id_path_validation(client_as) -> None:  # type: ignore[no-untyped-def]
    assert client_as("ADMIN").get("/api/v1/users/not-a-uuid").status_code == 422
    assert client_as("ADMIN").get("/api/v1/users/00000000-0000-0000-0000-000000000000").status_code == 404

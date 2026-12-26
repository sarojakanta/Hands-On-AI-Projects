"""Human-in-the-loop approvals: decide, simulated execution, four-eyes, closure, audit log."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from database.session import get_session_factory
from models.banking import Account, Transaction
from models.enums import ApprovalStatus, RiskCategory, TransactionStatus
from models.fraud import ApprovalRequest, FraudAlert, Investigation
from models.system import AuditLog
from tests.integration.test_agents import detail, start

pytestmark = pytest.mark.integration
A = "/api/v1/approvals"
INV = "/api/v1/investigations"


def own_alert(predicate=lambda t: True) -> str:  # type: ignore[no-untyped-def]
    """Create an alert on a transaction that has none, so these tests never compete with the agent
    tests for the few seeded CRITICAL alerts."""
    s = get_session_factory()()
    try:
        alerted = select(FraudAlert.transaction_id)
        for t in s.scalars(select(Transaction).where(Transaction.id.not_in(alerted)).order_by(Transaction.id)):
            if predicate(t):
                alert = FraudAlert(transaction_id=t.id, risk_score=91.0, risk_category=RiskCategory.CRITICAL,
                                   risk_factors=[], triggered_rules=[])
                s.add(alert)
                s.commit()
                return alert.id
    finally:
        s.close()
    raise AssertionError("no transaction without an alert")


def critical_case(client_as, predicate=lambda t: True) -> tuple[dict, str]:  # type: ignore[no-untyped-def,type-arg]
    """A case started by the analyst, plus the analyst's own FREEZE_TRANSACTION request (PENDING)."""
    analyst = client_as("FRAUD_ANALYST")
    d = detail(analyst, start(analyst, own_alert(predicate))["id"])
    for a in d["approval_requests"]:  # anything the agents proposed is decided first, to keep tests independent
        client_as("ADMIN").post(f"{A}/{a['id']}/decision", json={"decision": "REJECT", "comment": "test setup"})
    r = analyst.post(f"{INV}/{d['id']}/actions", json={"action_type": "FREEZE_TRANSACTION",
                                                        "justification": "Hold the payment while we call the customer"})
    assert r.status_code == 201, r.text
    return detail(analyst, d["id"]), r.json()["id"]


def audit_actions(entity_id: str) -> list[str]:
    s = get_session_factory()()
    try:
        return [r.action for r in s.scalars(select(AuditLog).where(AuditLog.entity_id == entity_id)
                                            .order_by(AuditLog.occurred_at))]
    finally:
        s.close()


def test_four_eyes_approve_executes_the_simulated_freeze_once(client_as, role_users, policies) -> None:  # type: ignore[no-untyped-def]
    analyst, admin = client_as("FRAUD_ANALYST"), client_as("ADMIN")
    d, approval_id = critical_case(client_as)
    view = analyst.get(f"{A}/{approval_id}").json()
    assert view["status"] == "PENDING" and view["requested_by"].startswith("user:")
    assert view["requested_by_user_id"] == role_users["FRAUD_ANALYST"]["id"] and not view["can_decide"]
    assert "Four-eyes" in view["cannot_decide_reason"] and view["target_state"]["status"] != "FROZEN"

    denied = analyst.post(f"{A}/{approval_id}/decision", json={"decision": "APPROVE", "comment": "Looks right"})
    assert denied.status_code == 403 and "Four-eyes" in denied.json()["detail"]
    assert admin.get(f"{A}/{approval_id}").json()["can_decide"]

    done = admin.post(f"{A}/{approval_id}/decision", json={"decision": "APPROVE", "comment": "Confirmed with case"})
    body = done.json()
    assert done.status_code == 200 and body["status"] == "EXECUTED", body
    assert body["execution_result"]["after"] == {"status": "FROZEN"} and body["execution_result"]["simulated"]
    assert body["target_state"]["status"] == "FROZEN" and body["decided_by_username"]
    s = get_session_factory()()
    try:
        assert s.get(Transaction, body["target_id"]).status == TransactionStatus.FROZEN
        assert s.get(Investigation, d["id"]).status.value == "IN_PROGRESS"  # nothing left to decide
    finally:
        s.close()

    again = admin.post(f"{A}/{approval_id}/decision", json={"decision": "REJECT", "comment": "Changed my mind"})
    assert again.status_code == 409
    assert admin.post(f"{A}/{approval_id}/execute").status_code == 409  # never twice
    actions = audit_actions(approval_id)
    assert actions.index("APPROVAL_DECIDED") < actions.index("ACTION_EXECUTED")
    history = analyst.get(f"{INV}/{d['id']}/history").json()
    assert {"INVESTIGATION_STARTED", "APPROVAL_REQUESTED", "APPROVAL_DECIDED", "ACTION_EXECUTED"} <= {
        h["action"] for h in history}


def test_reject_human_proposal_then_propose_again(client_as, policies) -> None:  # type: ignore[no-untyped-def]
    analyst, admin = client_as("FRAUD_ANALYST"), client_as("ADMIN")
    d, _ = critical_case(client_as)
    first = analyst.post(f"{INV}/{d['id']}/actions", json={"action_type": "BLOCK_ACCOUNT",
                                                            "justification": "Several red flags on this account"})
    assert first.status_code == 201, first.text
    a = first.json()
    assert a["requested_by"].startswith("user:") and a["target_type"] == "ACCOUNT"
    dup = analyst.post(f"{INV}/{d['id']}/actions", json={"action_type": "BLOCK_ACCOUNT", "justification": "Again pls"})
    assert dup.status_code == 409
    rejected = admin.post(f"{A}/{a['id']}/decision", json={"decision": "REJECT", "comment": "Not enough evidence"})
    assert rejected.json()["status"] == "REJECTED" and rejected.json()["execution_result"] is None
    s = get_session_factory()()
    try:
        assert s.get(Account, a["target_id"]).status.value != "FROZEN"
    finally:
        s.close()
    assert analyst.post(f"{INV}/{d['id']}/actions", json={
        "action_type": "BLOCK_ACCOUNT", "justification": "New evidence from the customer call"}).status_code == 201


def test_validation_and_targets_from_case_data(client_as, policies) -> None:  # type: ignore[no-untyped-def]
    analyst, admin = client_as("FRAUD_ANALYST"), client_as("ADMIN")
    _, approval_id = critical_case(client_as)
    assert admin.post(f"{A}/{approval_id}/decision", json={"decision": "APPROVE", "comment": "ok"}).status_code == 422
    assert admin.post(f"{A}/{approval_id}/decision", json={"decision": "MAYBE", "comment": "fine fine"}).status_code == 422
    assert admin.post(f"{A}/{approval_id}/decision", json={"decision": "APPROVE", "comment": "fine fine",
                                                          "target_id": "ACC-OTHER"}).status_code == 422
    d = detail(analyst, start(analyst, own_alert(lambda t: t.beneficiary_id is None))["id"])
    no_payee = analyst.post(f"{INV}/{d['id']}/actions", json={"action_type": "BLOCK_BENEFICIARY",
                                                               "justification": "Block the payee please"})
    assert no_payee.status_code == 400 and "does not apply" in no_payee.json()["detail"]
    assert analyst.post(f"{INV}/{d['id']}/actions", json={"action_type": "CLOSE_INVESTIGATION",
                                                           "justification": "close via actions"}).status_code == 422
    assert admin.get(f"{A}/00000000-0000-0000-0000-000000000000").status_code == 404


def test_permissions(client, client_as, policies) -> None:  # type: ignore[no-untyped-def]
    d, approval_id = critical_case(client_as)
    assert client.get(A).status_code == 401
    for role in ("READ_ONLY", "INVESTIGATOR"):
        assert client_as(role).get(A).status_code == 403
        assert client_as(role).post(f"{A}/{approval_id}/decision",
                                    json={"decision": "APPROVE", "comment": "let me in"}).status_code == 403
    # Investigators may propose, but only on cases assigned to them.
    unassigned = client_as("INVESTIGATOR").post(f"{INV}/{d['id']}/actions", json={
        "action_type": "FREEZE_TRANSACTION", "justification": "not my case"})
    assert unassigned.status_code == 404
    assert client_as("INVESTIGATOR").get(f"{INV}/{d['id']}/history").status_code == 404
    assert client_as("FRAUD_ANALYST").get("/api/v1/audit").status_code == 403  # audit:read is ADMIN only
    assert client_as("FRAUD_ANALYST").get(A, params={"status": "PENDING"}).status_code == 200


def test_close_requires_decided_actions_and_a_second_person(client_as, policies) -> None:  # type: ignore[no-untyped-def]
    analyst, admin = client_as("FRAUD_ANALYST"), client_as("ADMIN")
    d, approval_id = critical_case(client_as)
    close = {"outcome": "CONFIRMED_FRAUD", "comment": "Customer confirmed the payment was not theirs"}
    blocked = analyst.post(f"{INV}/{d['id']}/close-request", json=close)
    assert blocked.status_code == 400 and "open action request" in blocked.json()["detail"]
    admin.post(f"{A}/{approval_id}/decision", json={"decision": "APPROVE", "comment": "Freeze confirmed"})
    req = analyst.post(f"{INV}/{d['id']}/close-request", json=close)
    assert req.status_code == 201 and req.json()["action_type"] == "CLOSE_INVESTIGATION"
    assert analyst.post(f"{INV}/{d['id']}/close-request", json=close).status_code == 409  # one at a time
    assert analyst.post(f"{A}/{req.json()['id']}/decision",
                        json={"decision": "APPROVE", "comment": "self approve"}).status_code == 403
    done = admin.post(f"{A}/{req.json()['id']}/decision", json={"decision": "APPROVE", "comment": "Agree, close it"})
    assert done.json()["status"] == "EXECUTED", done.json()
    s = get_session_factory()()
    try:
        inv = s.get(Investigation, d["id"])
        assert inv.status.value == "CLOSED" and inv.outcome == "CONFIRMED_FRAUD" and inv.closed_at
        assert s.get(FraudAlert, inv.alert_id).status.value == "CONFIRMED_FRAUD"
    finally:
        s.close()
    assert analyst.post(f"{INV}/{d['id']}/rerun").status_code == 400
    assert analyst.post(f"{INV}/{d['id']}/actions", json={"action_type": "BLOCK_ACCOUNT",
                                                           "justification": "after close"}).status_code == 400
    assert "INVESTIGATION_CLOSED" in {h["action"] for h in analyst.get(f"{INV}/{d['id']}/history").json()}


def test_failed_execution_stays_approved_and_can_be_retried(client_as, policies, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from services.approval_service import ApprovalService
    from services.errors import BusinessRuleError

    admin = client_as("ADMIN")
    _, approval_id = critical_case(client_as)
    real = ApprovalService._effect

    def flaky(self, a):  # type: ignore[no-untyped-def]
        raise BusinessRuleError("core banking simulator unavailable")

    monkeypatch.setattr(ApprovalService, "_effect", flaky)
    body = admin.post(f"{A}/{approval_id}/decision", json={"decision": "APPROVE", "comment": "Go ahead"}).json()
    assert body["status"] == "APPROVED" and "simulator unavailable" in body["execution_error"]
    assert body["target_state"]["status"] != "FROZEN"  # the claim was rolled back with the failed effect
    assert admin.post(f"{A}/{approval_id}/execute").status_code == 400  # still failing
    monkeypatch.setattr(ApprovalService, "_effect", real)
    retried = admin.post(f"{A}/{approval_id}/execute")
    assert retried.status_code == 200 and retried.json()["status"] == "EXECUTED"
    assert retried.json()["execution_error"] is None
    assert audit_actions(approval_id).count("ACTION_EXECUTION_FAILED") == 2


def test_four_eyes_can_be_switched_off(app, client_as, role_users, policies) -> None:  # type: ignore[no-untyped-def]
    from app.config import get_settings
    from models.enums import RoleName
    from security.permissions import ROLE_PERMISSIONS
    from security.principal import Principal
    from services.approval_service import ApprovalService

    _, approval_id = critical_case(client_as)
    analyst = Principal(role_users["FRAUD_ANALYST"]["id"], "analyst", frozenset({"FRAUD_ANALYST"}),
                        ROLE_PERMISSIONS[RoleName.FRAUD_ANALYST])
    s = get_session_factory()()
    try:
        settings = get_settings().model_copy(update={"approval_four_eyes": False})
        result = ApprovalService(s, settings, app.state.security.policy_engine).decide(
            analyst, approval_id, "REJECT", "Single-person mode in a test")
        assert result["status"] == "REJECTED"
        assert s.get(ApprovalRequest, approval_id).status == ApprovalStatus.REJECTED
    finally:
        s.close()


def test_audit_log_filters(client_as, policies) -> None:  # type: ignore[no-untyped-def]
    admin = client_as("ADMIN")
    _, approval_id = critical_case(client_as)
    admin.post(f"{A}/{approval_id}/decision", json={"decision": "REJECT", "comment": "Filter test reject"})
    page = admin.get("/api/v1/audit", params={"entity_id": approval_id}).json()
    assert page["total"] >= 1 and {i["entity_id"] for i in page["items"]} == {approval_id}
    decided = admin.get("/api/v1/audit", params={"action": "APPROVAL_DECIDED", "limit": 5}).json()
    assert decided["items"] and all(i["action"] == "APPROVAL_DECIDED" for i in decided["items"])
    assert "APPROVAL_DECIDED" in admin.get("/api/v1/audit/actions").json()
    assert admin.get("/api/v1/audit", params={"action": "bad action!"}).status_code == 422
    assert "password" not in str(admin.get("/api/v1/audit", params={"limit": 500}).json()).lower().replace(
        "password_changed", "").replace("password_reset", "")

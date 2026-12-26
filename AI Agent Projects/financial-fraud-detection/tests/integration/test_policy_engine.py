from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from models.enums import ApprovalActionType, ApprovalStatus
from models.fraud import ApprovalRequest
from models.system import AuditLog
from security.permissions import ROLE_PERMISSIONS, P
from security.policy_engine import (
    DuplicateExecutionError,
    PermissionLevel,
    PolicyEnforcementEngine,
    PolicyRequest,
    PolicyViolation,
    ToolPolicy,
    build_default_engine,
)
from security.principal import Principal
from models.enums import RoleName

pytestmark = pytest.mark.integration


def principal(role: RoleName, user_id: str = "user-1") -> Principal:
    return Principal(user_id=user_id, username=role.value.lower(), roles=frozenset({role.value}),
                     permissions=ROLE_PERMISSIONS[role])


ANALYST = principal(RoleName.FRAUD_ANALYST, "analyst-1")
READ_ONLY = principal(RoleName.READ_ONLY, "viewer-1")


@pytest.fixture
def engine() -> PolicyEnforcementEngine:
    return build_default_engine()


def make_approval(session, action: ApprovalActionType, target: str,  # type: ignore[no-untyped-def]
                  status: ApprovalStatus = ApprovalStatus.APPROVED) -> ApprovalRequest:
    approval = ApprovalRequest(action_type=action, target_entity_type="ACCOUNT", target_entity_id=target,
                               action_details={}, justification="test", status=status,
                               requested_by="investigation_agent", idempotency_key=str(uuid.uuid4()))
    session.add(approval)
    session.flush()
    return approval


def audit_rows(session, tool: str) -> list[AuditLog]:  # type: ignore[no-untyped-def]
    rows = session.scalars(select(AuditLog).where(AuditLog.action == "POLICY_DECISION")).all()
    return [r for r in rows if r.details.get("tool") == tool]


def test_unknown_tool_is_denied_by_default(engine, db_session) -> None:  # type: ignore[no-untyped-def]
    decision = engine.evaluate(PolicyRequest("funds.transfer", ANALYST, agent_name="supervisor"), db_session)
    assert not decision.allowed and "default deny" in decision.reason


def test_principal_is_required(engine, db_session) -> None:  # type: ignore[no-untyped-def]
    assert not engine.evaluate(PolicyRequest("transactions.read", None, agent_name="x"), db_session).allowed


def test_agent_read_tool_allowed_for_permitted_user(engine, db_session) -> None:  # type: ignore[no-untyped-def]
    decision = engine.evaluate(PolicyRequest("transactions.read", ANALYST, agent_name="transaction_agent"), db_session)
    assert decision.allowed and decision.level == PermissionLevel.READ


def test_agent_inherits_user_permissions(engine, db_session) -> None:  # type: ignore[no-untyped-def]
    # READ_ONLY users cannot read transactions, so an agent acting for them cannot either.
    decision = engine.evaluate(PolicyRequest("transactions.read", READ_ONLY, agent_name="transaction_agent"),
                               db_session)
    assert not decision.allowed and "Missing permission" in decision.reason


def test_agent_can_prepare_but_never_execute(engine, db_session) -> None:  # type: ignore[no-untyped-def]
    assert engine.evaluate(PolicyRequest("action.propose", ANALYST, agent_name="investigation_agent"),
                           db_session).allowed
    approval = make_approval(db_session, ApprovalActionType.BLOCK_ACCOUNT, "ACC-1")
    decision = engine.evaluate(
        PolicyRequest("account.block", ANALYST, agent_name="investigation_agent", resource_type="ACCOUNT",
                      resource_id="ACC-1", approval_id=approval.id),
        db_session,
    )
    assert not decision.allowed and "Agents may not invoke EXECUTE" in decision.reason


def test_tool_restricted_to_listed_agents(db_session) -> None:  # type: ignore[no-untyped-def]
    engine = PolicyEnforcementEngine([
        ToolPolicy("graph.query", PermissionLevel.READ, P.TRANSACTIONS_READ, frozenset({"knowledge_graph_agent"}))
    ])
    assert engine.evaluate(PolicyRequest("graph.query", ANALYST, agent_name="knowledge_graph_agent"), db_session).allowed
    denied = engine.evaluate(PolicyRequest("graph.query", ANALYST, agent_name="reporting_agent"), db_session)
    assert not denied.allowed and "not allowed" in denied.reason


@pytest.mark.parametrize(
    ("status", "action", "target", "reason"),
    [
        (None, None, "ACC-9", "required"),
        (ApprovalStatus.PENDING, ApprovalActionType.BLOCK_ACCOUNT, "ACC-9", "PENDING"),
        (ApprovalStatus.REJECTED, ApprovalActionType.BLOCK_ACCOUNT, "ACC-9", "REJECTED"),
        (ApprovalStatus.APPROVED, ApprovalActionType.BLOCK_CARD, "ACC-9", "different action"),
        (ApprovalStatus.APPROVED, ApprovalActionType.BLOCK_ACCOUNT, "ACC-OTHER", "different target"),
    ],
)
def test_execute_requires_matching_approved_request(engine, db_session, status, action, target,  # type: ignore[no-untyped-def]
                                                    reason) -> None:
    approval_id = make_approval(db_session, action, target, status).id if status else None
    decision = engine.evaluate(
        PolicyRequest("account.block", ANALYST, resource_type="ACCOUNT", resource_id="ACC-9", approval_id=approval_id),
        db_session,
    )
    assert not decision.allowed and reason in decision.reason


def test_execute_runs_once_and_duplicates_are_blocked(engine, db_session) -> None:  # type: ignore[no-untyped-def]
    approval = make_approval(db_session, ApprovalActionType.FREEZE_TRANSACTION, "TXN-1")
    calls: list[str] = []
    req = PolicyRequest("transaction.freeze", ANALYST, resource_type="TRANSACTION", resource_id="TXN-1",
                        approval_id=approval.id)

    assert engine.invoke(req, db_session, lambda: calls.append("frozen") or "done") == "done"
    db_session.refresh(approval)
    assert approval.status == ApprovalStatus.EXECUTED and approval.executed_at is not None

    with pytest.raises(PolicyViolation, match="already executed"):
        engine.invoke(req, db_session, lambda: calls.append("frozen-again"))
    assert calls == ["frozen"]


def test_atomic_claim_blocks_race(engine, db_session) -> None:  # type: ignore[no-untyped-def]
    """Simulates a second worker executing between our check and our claim."""
    approval = make_approval(db_session, ApprovalActionType.BLOCK_CARD, "CARD-1")
    req = PolicyRequest("card.block", ANALYST, resource_type="CARD", resource_id="CARD-1", approval_id=approval.id)
    original = engine.evaluate

    def evaluate_then_lose_race(*args, **kwargs):  # type: ignore[no-untyped-def]
        decision = original(*args, **kwargs)
        db_session.query(ApprovalRequest).filter_by(id=approval.id).update(
            {"status": ApprovalStatus.EXECUTED}, synchronize_session="fetch")
        return decision

    engine.evaluate = evaluate_then_lose_race  # type: ignore[method-assign]
    with pytest.raises(DuplicateExecutionError):
        engine.invoke(req, db_session, lambda: pytest.fail("must not execute"))


def test_denied_invoke_never_calls_tool(engine, db_session) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(PolicyViolation):
        engine.invoke(PolicyRequest("users.delete_all", ANALYST), db_session, lambda: pytest.fail("called"))


def test_user_without_permission_cannot_execute_even_with_approval(engine, db_session) -> None:  # type: ignore[no-untyped-def]
    investigator = principal(RoleName.INVESTIGATOR, "inv-1")
    approval = make_approval(db_session, ApprovalActionType.BLOCK_BENEFICIARY, "BEN-1")
    decision = engine.evaluate(PolicyRequest("beneficiary.block", investigator, resource_id="BEN-1",
                                             approval_id=approval.id), db_session)
    assert not decision.allowed and "Missing permission" in decision.reason


def test_every_decision_is_audited(engine, db_session) -> None:  # type: ignore[no-untyped-def]
    engine.evaluate(PolicyRequest("knowledge.search", ANALYST, agent_name="compliance_agent"), db_session)
    engine.evaluate(PolicyRequest("knowledge.search", READ_ONLY, agent_name="compliance_agent"), db_session)
    db_session.flush()
    # The database is shared per session, and the Phase 6 agent tests also audit knowledge.search
    # (as agent "compliance"), so only look at this test's agent name.
    rows = [r for r in audit_rows(db_session, "knowledge.search") if r.actor_id == "compliance_agent"]
    assert sorted(r.outcome for r in rows) == ["ALLOWED", "DENIED"]
    assert all(r.actor_type == "AGENT" for r in rows)


def test_registry_rules() -> None:
    engine = build_default_engine()
    with pytest.raises(ValueError):
        engine.register(engine.tools[0])
    with pytest.raises(ValueError, match="approval_action"):
        ToolPolicy("x.execute", PermissionLevel.EXECUTE, P.APPROVALS_DECIDE)
    assert all(p.approval_action is not None for p in engine.tools if p.level == PermissionLevel.EXECUTE)
    assert all(p.allowed_agents == frozenset() for p in engine.tools if p.level == PermissionLevel.EXECUTE)

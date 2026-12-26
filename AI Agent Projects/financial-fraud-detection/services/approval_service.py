r"""Human-in-the-loop approvals: propose, decide, execute (simulated), close investigations.

Flow::

    PENDING --approve--> APPROVED --execute--> EXECUTED
            \--reject--> REJECTED

* Agents and humans can only *propose* (``action.propose``, PREPARE level). Targets always come
  from the case data (the alerted transaction's id, card, payee or account), never from free text.
* Deciding is an atomic ``PENDING -> APPROVED/REJECTED`` update (a concurrent second decision gets
  409). With ``APPROVAL_FOUR_EYES`` the decider must not be the user the request was made for (the
  user who started the agent run, or who proposed it).
* The decision is committed first. Execution then runs in its own transaction through the Policy
  Enforcement Engine's EXECUTE tools, which require the APPROVED request and flip it to EXECUTED
  atomically, so an action can never run twice. If execution fails, the request stays APPROVED with
  ``execution_error`` and can be retried.
* Effects are **simulated**: they change status fields in this POC's synthetic database only.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from agents.reporting import ACTION_TARGETS
from app.config import Settings
from app.logging_config import get_logger
from models.auth import User
from models.banking import Account, Beneficiary, Card, Transaction
from models.enums import (
    AccountStatus,
    AlertStatus,
    ApprovalActionType,
    ApprovalStatus,
    CardStatus,
    InvestigationStatus,
    TransactionStatus,
)
from models.fraud import ApprovalRequest, FraudAlert, Investigation
from models.system import AuditLog
from security.audit import AuditAction, AuditService
from security.permissions import P
from security.policy_engine import DuplicateExecutionError, PolicyEnforcementEngine, PolicyRequest, PolicyViolation
from security.principal import Principal
from services.confirmation_service import confirmation_summary, settle_hold_on_case_close
from services.errors import BusinessRuleError, ConflictError, ForbiddenError, NotFoundError

logger = get_logger(__name__)

EXECUTE_TOOLS = {
    ApprovalActionType.FREEZE_TRANSACTION: "transaction.freeze",
    ApprovalActionType.BLOCK_CARD: "card.block",
    ApprovalActionType.BLOCK_BENEFICIARY: "beneficiary.block",
    ApprovalActionType.BLOCK_ACCOUNT: "account.block",
    ApprovalActionType.CLOSE_INVESTIGATION: "investigation.close",
}
OUTCOMES = {"CONFIRMED_FRAUD": AlertStatus.CONFIRMED_FRAUD, "FALSE_POSITIVE": AlertStatus.DISMISSED}
OPEN = (ApprovalStatus.PENDING, ApprovalStatus.APPROVED)
# Lifecycle events shown in an investigation's history (policy decisions are in the full audit log).
HISTORY_ACTIONS = (AuditAction.INVESTIGATION_STARTED, AuditAction.INVESTIGATION_COMPLETED,
                   AuditAction.INVESTIGATION_NOTE_ADDED, AuditAction.INVESTIGATION_ASSIGNED,
                   AuditAction.INVESTIGATION_CLOSED, AuditAction.APPROVAL_REQUESTED, AuditAction.APPROVAL_DECIDED,
                   AuditAction.ACTION_EXECUTED, AuditAction.ACTION_EXECUTION_FAILED, AuditAction.ALERT_STATUS_CHANGED)


def _utcnow() -> datetime:
    return datetime.now(UTC)


class ApprovalService:
    def __init__(self, session: Session, settings: Settings, policy: PolicyEnforcementEngine) -> None:
        self.session = session
        self.settings = settings
        self.policy = policy
        self.audit = AuditService(session)

    # ------------------------------------------------------------------ reads
    def _get(self, approval_id: str) -> ApprovalRequest:
        a = self.session.get(ApprovalRequest, approval_id)
        if a is None:
            raise NotFoundError("Approval request", approval_id)
        return a

    def investigation_for(self, principal: Principal, investigation_id: str) -> Investigation:
        """The case, if this principal may read it (investigators: assigned cases only; else 404)."""
        inv = self.session.get(Investigation, investigation_id)
        can_all = P.INVESTIGATIONS_READ in principal.permissions
        assigned = P.INVESTIGATIONS_READ_ASSIGNED in principal.permissions and inv is not None \
            and inv.assigned_to_id == principal.user_id
        if inv is None or not (can_all or assigned):
            raise NotFoundError("Investigation", investigation_id)
        return inv

    def four_eyes_block(self, actor: Principal, a: ApprovalRequest) -> str | None:
        if self.settings.approval_four_eyes and a.requested_by_user_id and a.requested_by_user_id == actor.user_id:
            return ("Four-eyes rule: you requested this action (or started the agent run that proposed it); "
                    "another user must decide it")
        return None

    def list(self, *, status: str | None, action_type: str | None, investigation_id: str | None,
             limit: int, offset: int) -> dict[str, Any]:
        stmt = select(ApprovalRequest)
        if status:
            stmt = stmt.where(ApprovalRequest.status == status)
        if action_type:
            stmt = stmt.where(ApprovalRequest.action_type == action_type)
        if investigation_id:
            stmt = stmt.where(ApprovalRequest.investigation_id == investigation_id)
        total = int(self.session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
        rows = self.session.scalars(stmt.order_by(ApprovalRequest.created_at.desc()).limit(limit).offset(offset))
        return {"items": [self.view(a) for a in rows], "total": total, "limit": limit, "offset": offset}

    def view(self, a: ApprovalRequest, actor: Principal | None = None, *, context: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": a.id, "investigation_id": a.investigation_id, "action_type": a.action_type.value,
            "target_type": a.target_entity_type, "target_id": a.target_entity_id, "status": a.status.value,
            "justification": a.justification, "details": a.action_details, "requested_by": a.requested_by,
            "requested_by_user_id": a.requested_by_user_id, "decided_by_id": a.decided_by_id,
            "decided_at": a.decided_at, "decision_comment": a.decision_comment, "executed_at": a.executed_at,
            "execution_result": a.execution_result, "execution_error": a.execution_error,
            "created_at": a.created_at, "simulated": True}
        if context:
            inv = self.session.get(Investigation, a.investigation_id) if a.investigation_id else None
            alert = inv.alert if inv else None
            out["investigation"] = ({"id": inv.id, "case_number": inv.case_number, "status": inv.status.value,
                                     "summary": (inv.summary or "")[:600],
                                     "likely_scenario": (inv.report or {}).get("likely_scenario"),
                                     "risk_score": alert.risk_score if alert else None,
                                     "risk_category": alert.risk_category.value if alert else None,
                                     "transaction_id": alert.transaction_id if alert else None} if inv else None)
            out["target_state"] = self.target_state(a.target_entity_type, a.target_entity_id)
            txn_id = (a.action_details or {}).get("transaction_id") or (alert.transaction_id if alert else None)
            out["customer_confirmation"] = confirmation_summary(self.session, txn_id)
            names = self._usernames({a.requested_by_user_id, a.decided_by_id})
            out["requested_by_username"] = names.get(a.requested_by_user_id or "")
            out["decided_by_username"] = names.get(a.decided_by_id or "")
            if actor is not None:
                blocked = self.four_eyes_block(actor, a)
                out["can_decide"] = (a.status == ApprovalStatus.PENDING and P.APPROVALS_DECIDE in actor.permissions
                                     and blocked is None)
                out["cannot_decide_reason"] = blocked
        return out

    def detail(self, actor: Principal, approval_id: str) -> dict[str, Any]:
        return self.view(self._get(approval_id), actor, context=True)

    def target_state(self, target_type: str, target_id: str) -> dict[str, Any] | None:
        s = self.session
        if target_type == "TRANSACTION" and (t := s.get(Transaction, target_id)):
            return {"status": t.status.value, "amount": float(t.amount), "customer_id": t.customer_id}
        if target_type == "CARD" and (c := s.get(Card, target_id)):
            return {"status": c.status.value, "masked_pan": c.masked_pan, "customer_id": c.customer_id}
        if target_type == "BENEFICIARY" and (b := s.get(Beneficiary, target_id)):
            return {"is_blocked": b.is_blocked, "country": b.country, "customer_id": b.customer_id}
        if target_type == "ACCOUNT" and (acc := s.get(Account, target_id)):
            return {"status": acc.status.value, "customer_id": acc.customer_id}
        if target_type == "INVESTIGATION" and (inv := s.get(Investigation, target_id)):
            return {"status": inv.status.value, "outcome": inv.outcome}
        return None

    def _usernames(self, ids: set[str | None]) -> dict[str, str]:
        wanted = {i for i in ids if i}
        if not wanted:
            return {}
        return dict(self.session.execute(select(User.id, User.username).where(User.id.in_(wanted))).all())

    def history(self, inv: Investigation) -> list[dict[str, Any]]:
        approval_ids = list(self.session.scalars(select(ApprovalRequest.id)
                                                 .where(ApprovalRequest.investigation_id == inv.id)))
        rows = self.session.scalars(
            select(AuditLog).where(AuditLog.action.in_([str(a) for a in HISTORY_ACTIONS]),
                                   AuditLog.entity_id.in_([inv.id, inv.alert_id, *approval_ids]))
            .order_by(AuditLog.occurred_at)).all()
        names = self._usernames({r.actor_id for r in rows})
        return [{"at": r.occurred_at, "action": r.action, "actor": names.get(r.actor_id or "", r.actor_id),
                 "actor_type": r.actor_type, "outcome": r.outcome, "entity_type": r.entity_type,
                 "entity_id": r.entity_id, "details": r.details} for r in rows]

    # ------------------------------------------------------------------ propose
    def _open_requests(self, investigation_id: str, *, exclude: str | None = None) -> list[ApprovalRequest]:
        stmt = select(ApprovalRequest).where(ApprovalRequest.investigation_id == investigation_id,
                                             ApprovalRequest.status.in_(OPEN))
        if exclude:
            stmt = stmt.where(ApprovalRequest.id != exclude)
        return list(self.session.scalars(stmt))

    def _create(self, actor: Principal, inv: Investigation, action: ApprovalActionType, target_type: str,
                target_id: str, justification: str, details: dict[str, Any]) -> ApprovalRequest:
        same = self.session.scalars(select(ApprovalRequest).where(
            ApprovalRequest.investigation_id == inv.id, ApprovalRequest.action_type == action,
            ApprovalRequest.target_entity_id == target_id,
            ApprovalRequest.status.in_((*OPEN, ApprovalStatus.EXECUTED)))).first()
        if same is not None:
            raise ConflictError(f"{action.value} for {target_id} is already {same.status.value}")

        def create() -> ApprovalRequest:
            a = ApprovalRequest(
                investigation_id=inv.id, action_type=action, target_entity_type=target_type,
                target_entity_id=target_id, action_details={**details, "proposed_by": "user", "simulated": True},
                justification=justification.strip()[:2000], status=ApprovalStatus.PENDING,
                requested_by=f"user:{actor.username}"[:64], requested_by_user_id=actor.user_id,
                # Human proposals may be repeated after a rejection, so the key includes a random part.
                idempotency_key=hashlib.sha256(f"{inv.id}:{action.value}:{target_id}:{uuid.uuid4()}".encode())
                .hexdigest())
            self.session.add(a)
            self.session.flush()
            return a

        a = self.policy.invoke(PolicyRequest("action.propose", actor, resource_type=target_type,
                                             resource_id=target_id), self.session, create)
        self.audit.record(AuditAction.APPROVAL_REQUESTED, actor_id=actor.user_id, entity_type="APPROVAL",
                          entity_id=a.id, details={"investigation_id": inv.id, "action": action.value,
                                                   "target_type": target_type, "target_id": target_id})
        return a

    def propose(self, actor: Principal, investigation_id: str, action: ApprovalActionType,
                justification: str) -> ApprovalRequest:
        inv = self.investigation_for(actor, investigation_id)
        if inv.status == InvestigationStatus.CLOSED:
            raise BusinessRuleError("The investigation is closed")
        if action not in ACTION_TARGETS:
            raise BusinessRuleError("Use the close request to close an investigation")
        target_type, field = ACTION_TARGETS[action]
        txn = self.session.get(Transaction, inv.alert.transaction_id)
        target = getattr(txn, field, None) if txn else None
        if not target:
            raise BusinessRuleError(f"{action.value} does not apply to this case (the transaction has no {field})")
        a = self._create(actor, inv, action, target_type, target, justification,
                         {"transaction_id": inv.alert.transaction_id, "risk_score": inv.alert.risk_score})
        inv.status = InvestigationStatus.AWAITING_APPROVAL
        self.session.flush()
        return a

    def request_close(self, actor: Principal, investigation_id: str, outcome: str, comment: str) -> ApprovalRequest:
        inv = self.investigation_for(actor, investigation_id)
        if outcome not in OUTCOMES:
            raise BusinessRuleError(f"Outcome must be one of {', '.join(OUTCOMES)}")
        if inv.status == InvestigationStatus.CLOSED:
            raise BusinessRuleError("The investigation is already closed")
        if inv.run_status == "RUNNING":
            raise ConflictError("An agent run is in progress; wait for it to finish")
        pending = [a for a in self._open_requests(inv.id) if a.action_type != ApprovalActionType.CLOSE_INVESTIGATION]
        if pending:
            raise BusinessRuleError(f"Decide the {len(pending)} open action request(s) first")
        a = self._create(actor, inv, ApprovalActionType.CLOSE_INVESTIGATION, "INVESTIGATION", inv.id, comment,
                         {"outcome": outcome})
        inv.status = InvestigationStatus.AWAITING_APPROVAL
        self.session.flush()
        return a

    # ------------------------------------------------------------------ decide
    def decide(self, actor: Principal, approval_id: str, decision: Literal["APPROVE", "REJECT"],
               comment: str) -> dict[str, Any]:
        a = self._get(approval_id)
        if a.status != ApprovalStatus.PENDING:
            raise ConflictError(f"Approval request is already {a.status.value}")
        blocked = self.four_eyes_block(actor, a)
        if blocked:
            raise ForbiddenError(blocked)
        new = ApprovalStatus.APPROVED if decision == "APPROVE" else ApprovalStatus.REJECTED
        changed = self.session.execute(
            update(ApprovalRequest).where(ApprovalRequest.id == a.id, ApprovalRequest.status == ApprovalStatus.PENDING)
            .values(status=new, decided_by_id=actor.user_id, decided_at=_utcnow(), decision_comment=comment.strip())
            .execution_options(synchronize_session="fetch")).rowcount
        if changed != 1:
            raise ConflictError("Approval request was decided by someone else")
        self.audit.record(AuditAction.APPROVAL_DECIDED, actor_id=actor.user_id, entity_type="APPROVAL", entity_id=a.id,
                          details={"decision": new.value, "action": a.action_type.value, "target_id": a.target_entity_id,
                                   "investigation_id": a.investigation_id, "comment_chars": len(comment.strip())})
        if new == ApprovalStatus.REJECTED:
            self._sync_investigation(a.investigation_id)
        self.session.commit()  # the decision stands even if execution fails below
        if new == ApprovalStatus.APPROVED:
            self.execute(actor, a.id, raise_on_error=False)
        return self.view(self._get(a.id), actor, context=True)

    # ------------------------------------------------------------------ execute
    def execute(self, actor: Principal, approval_id: str, *, raise_on_error: bool = True) -> dict[str, Any]:
        a = self._get(approval_id)
        if a.status == ApprovalStatus.EXECUTED:
            raise ConflictError("Action already executed")
        if a.status != ApprovalStatus.APPROVED:
            raise BusinessRuleError(f"Only APPROVED requests can be executed (this one is {a.status.value})")
        blocked = self.four_eyes_block(actor, a)
        if blocked:
            raise ForbiddenError(blocked)
        action, target_type, target_id = a.action_type, a.target_entity_type, a.target_entity_id
        try:
            result = self.policy.invoke(
                PolicyRequest(EXECUTE_TOOLS[action], actor, resource_type=target_type, resource_id=target_id,
                              approval_id=a.id), self.session, self._effect, a)
            a.execution_result, a.execution_error = result, None
            self.audit.record(AuditAction.ACTION_EXECUTED, actor_id=actor.user_id, entity_type="APPROVAL",
                              entity_id=a.id, details={"action": action.value, "target_id": target_id,
                                                       "investigation_id": a.investigation_id, "simulated": True})
            self._sync_investigation(a.investigation_id)
            self.session.commit()
        except DuplicateExecutionError as exc:
            self.session.rollback()
            raise ConflictError("Action already executed") from exc
        except (PolicyViolation, BusinessRuleError, NotFoundError) as exc:
            self.session.rollback()
            reason = exc.decision.reason if isinstance(exc, PolicyViolation) else str(exc)
            a = self._get(approval_id)
            a.execution_error = reason[:1000]
            self.audit.record(AuditAction.ACTION_EXECUTION_FAILED, actor_id=actor.user_id, outcome="FAILURE",
                              entity_type="APPROVAL", entity_id=a.id,
                              details={"action": action.value, "target_id": target_id, "reason": reason})
            self.session.commit()
            logger.warning("Approved action failed", extra={"approval_id": a.id, "reason": reason})
            if raise_on_error:
                raise BusinessRuleError(f"Execution failed: {reason}") from exc
        return self.view(self._get(approval_id), actor, context=True)

    def _effect(self, a: ApprovalRequest) -> dict[str, Any]:
        """The simulated change. Runs inside the policy engine after it claimed the approval."""
        s, now = self.session, _utcnow().isoformat()
        if a.action_type == ApprovalActionType.FREEZE_TRANSACTION:
            t = s.get(Transaction, a.target_entity_id) or _missing("Transaction", a.target_entity_id)
            before, t.status = t.status.value, TransactionStatus.FROZEN
            return {"before": {"status": before}, "after": {"status": t.status.value}, "at": now, "simulated": True}
        if a.action_type == ApprovalActionType.BLOCK_CARD:
            c = s.get(Card, a.target_entity_id) or _missing("Card", a.target_entity_id)
            before, c.status = c.status.value, CardStatus.BLOCKED
            return {"before": {"status": before}, "after": {"status": c.status.value}, "at": now, "simulated": True}
        if a.action_type == ApprovalActionType.BLOCK_BENEFICIARY:
            b = s.get(Beneficiary, a.target_entity_id) or _missing("Beneficiary", a.target_entity_id)
            before, b.is_blocked = b.is_blocked, True
            return {"before": {"is_blocked": before}, "after": {"is_blocked": True}, "at": now, "simulated": True}
        if a.action_type == ApprovalActionType.BLOCK_ACCOUNT:
            acc = s.get(Account, a.target_entity_id) or _missing("Account", a.target_entity_id)
            before, acc.status = acc.status.value, AccountStatus.FROZEN
            return {"before": {"status": before}, "after": {"status": acc.status.value}, "at": now, "simulated": True}
        if a.action_type == ApprovalActionType.CLOSE_INVESTIGATION:
            return self._close(a, now)
        raise BusinessRuleError(f"No executor for {a.action_type.value}")  # pragma: no cover

    def _close(self, a: ApprovalRequest, now: str) -> dict[str, Any]:
        inv = self.session.get(Investigation, a.target_entity_id) or _missing("Investigation", a.target_entity_id)
        pending = self._open_requests(inv.id, exclude=a.id)
        if pending:
            raise BusinessRuleError(f"{len(pending)} other action request(s) are still open")
        outcome = (a.action_details or {}).get("outcome")
        if outcome not in OUTCOMES:
            raise BusinessRuleError("Close request has no valid outcome")
        before = inv.status.value
        inv.status, inv.outcome, inv.closed_at = InvestigationStatus.CLOSED, outcome, _utcnow()
        alert = self.session.get(FraudAlert, inv.alert_id)
        alert_before = alert.status.value if alert else None
        if alert is not None and alert.status != OUTCOMES[outcome]:
            alert.status = OUTCOMES[outcome]
            self.audit.record(AuditAction.ALERT_STATUS_CHANGED, actor_id=a.decided_by_id, entity_type="ALERT",
                              entity_id=alert.id, details={"from": alert_before, "to": alert.status.value,
                                                           "reason": f"investigation closed as {outcome}"})
        hold = settle_hold_on_case_close(self.session, inv, outcome, a.decided_by_id)
        self.audit.record(AuditAction.INVESTIGATION_CLOSED, actor_id=a.decided_by_id, entity_type="INVESTIGATION",
                          entity_id=inv.id, details={"outcome": outcome, "approval_id": a.id,
                                                     "requested_by": a.requested_by_user_id, "hold": hold})
        return {"before": {"status": before, "alert_status": alert_before},
                "after": {"status": "CLOSED", "outcome": outcome, "alert_status": alert.status.value if alert else None,
                          **({"customer_confirmation": hold} if hold else {})},
                "at": now, "simulated": True}

    def _sync_investigation(self, investigation_id: str | None) -> None:
        """AWAITING_APPROVAL -> IN_PROGRESS once nothing is waiting for a decision."""
        if not investigation_id:
            return
        inv = self.session.get(Investigation, investigation_id)
        if inv is None or inv.status != InvestigationStatus.AWAITING_APPROVAL:
            return
        waiting = self.session.scalar(select(func.count()).select_from(ApprovalRequest).where(
            ApprovalRequest.investigation_id == inv.id,
            or_(ApprovalRequest.status == ApprovalStatus.PENDING,
                ApprovalRequest.status == ApprovalStatus.APPROVED)))
        if not waiting:
            inv.status = InvestigationStatus.IN_PROGRESS


def _missing(entity: str, ident: str):  # type: ignore[no-untyped-def]
    raise NotFoundError(entity, ident)

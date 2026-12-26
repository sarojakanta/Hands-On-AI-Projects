"""Customer confirmations (simulation): automatic hold + "Was this you?" challenge.

Flow::

    ingest -> score -> category >= AUTO_HOLD_MIN_CATEGORY ?  -> transaction HELD + challenge PENDING
        customer "Yes, it was me"   -> CONFIRMED: transaction FLAGGED (released), alert DISMISSED
        customer "No, it wasn't me" -> REJECTED: customer-authorised FREEZE_TRANSACTION + BLOCK_CARD
                                       (or BLOCK_BENEFICIARY), executed through the policy engine;
                                       a case is opened and the alert goes UNDER_INVESTIGATION
        no answer in time           -> EXPIRED: stays HELD for an analyst
        analyst                     -> RELEASED (transaction FLAGGED) or KEPT (stays HELD)

The customer side is an in-app simulator only: no e-mail, SMS or push message is sent, and every
effect changes status fields in this POC's synthetic database only.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.config import Settings
from app.logging_config import get_logger
from models.banking import Card, Customer, Merchant, Transaction
from models.enums import (
    AlertStatus,
    ApprovalActionType,
    ApprovalStatus,
    ChallengeStatus,
    EvidenceType,
    InvestigationStatus,
    RiskCategory,
    TransactionStatus,
)
from models.fraud import ApprovalRequest, CustomerChallenge, FraudAlert, Investigation, InvestigationEvidence
from security.audit import AuditAction, AuditService
from security.permissions import P
from security.policy_engine import PolicyEnforcementEngine
from security.principal import Principal
from services.errors import BusinessRuleError, ConflictError, NotFoundError

logger = get_logger(__name__)

_RANK = {RiskCategory.LOW: 0, RiskCategory.MEDIUM: 1, RiskCategory.HIGH: 2, RiskCategory.CRITICAL: 3}
_MIN_RANK = {"HIGH": 2, "CRITICAL": 3}
SYSTEM_ACTOR = "system:customer-confirmation"
# Holds an analyst may still decide: the customer has not answered (yet).
ANALYST_DECIDABLE = (ChallengeStatus.PENDING, ChallengeStatus.EXPIRED)


def _utcnow() -> datetime:
    return datetime.now(UTC)


STATUS_LABELS = {
    ChallengeStatus.PENDING: "Waiting for the customer",
    ChallengeStatus.CONFIRMED: "Customer: it was me",
    ChallengeStatus.REJECTED: "Customer: it wasn't me",
    ChallengeStatus.EXPIRED: "No answer (expired)",
    ChallengeStatus.RELEASED: "Hold released",
    ChallengeStatus.KEPT: "Hold kept",
}


def confirmation_summary(session: Session, transaction_id: str | None) -> dict[str, Any] | None:
    """Customer confirmation state for a transaction, for the case and approval pages (None if none)."""
    if not transaction_id:
        return None
    ch = session.scalar(select(CustomerChallenge).where(CustomerChallenge.transaction_id == transaction_id))
    if ch is None:
        return None
    status = ch.status
    if status == ChallengeStatus.PENDING and ch.expires_at <= _utcnow():
        status = ChallengeStatus.EXPIRED  # display only; the sweep on the confirmations page records it
    txn = session.get(Transaction, transaction_id)
    return {"challenge_id": ch.id, "status": status.value, "label": STATUS_LABELS[status],
            "expires_at": ch.expires_at, "answered_at": ch.answered_at, "resolved_at": ch.resolved_at,
            "transaction_status": txn.status.value if txn else None,
            "waiting": status == ChallengeStatus.PENDING}


def settle_hold_on_case_close(session: Session, inv: Investigation, outcome: str, actor_id: str | None) -> str | None:
    """A case on a HELD payment was closed: FALSE_POSITIVE releases the hold, CONFIRMED_FRAUD keeps it.
    Returns the new challenge status, or None if nothing was held."""
    alert = session.get(FraudAlert, inv.alert_id)
    txn = session.get(Transaction, alert.transaction_id) if alert else None
    if txn is None or txn.status != TransactionStatus.HELD:
        return None
    ch = session.scalar(select(CustomerChallenge).where(CustomerChallenge.transaction_id == txn.id))
    released = outcome == "FALSE_POSITIVE"
    if released:
        txn.status = TransactionStatus.FLAGGED
    now = _utcnow()
    comment = f"Case {inv.case_number} closed as {outcome}"
    new_status = ChallengeStatus.RELEASED if released else ChallengeStatus.KEPT
    if ch is not None and ch.status in ANALYST_DECIDABLE:
        ch.status, ch.resolved_by_id, ch.resolved_at, ch.resolution_comment = new_status, actor_id, now, comment
        ch.result = {**(ch.result or {}), "case_closed": outcome, "transaction_status": txn.status.value}
    AuditService(session).record(AuditAction.HOLD_RELEASED if released else AuditAction.HOLD_KEPT,
                                 actor_id=actor_id, entity_type="CHALLENGE" if ch else "TRANSACTION",
                                 entity_id=ch.id if ch else txn.id,
                                 details={"transaction_id": txn.id, "transaction_status": txn.status.value,
                                          "comment": comment, "investigation_id": inv.id})
    return new_status.value


def customer_principal(customer_id: str) -> Principal:
    """Principal that executes customer-authorised actions. Holds only approvals:decide."""
    return Principal(user_id=SYSTEM_ACTOR, username=f"customer:{customer_id}"[:64], roles=frozenset({"SYSTEM"}),
                     permissions=frozenset({P.APPROVALS_DECIDE}))


class ConfirmationService:
    def __init__(self, session: Session, settings: Settings, policy: PolicyEnforcementEngine,
                 clock: Callable[[], datetime] = _utcnow) -> None:
        self.session = session
        self.settings = settings
        self.policy = policy
        self.clock = clock
        self.audit = AuditService(session)

    # ------------------------------------------------------------------ hold
    def should_hold(self, category: RiskCategory | str | None) -> bool:
        threshold = _MIN_RANK.get(self.settings.auto_hold_min_category)
        if threshold is None or category is None:
            return False
        return _RANK[RiskCategory(category)] >= threshold

    def hold_existing(self, *, dry_run: bool = False, expiry_minutes: int | None = None) -> dict[str, Any]:
        """Apply the hold to transactions scored before this feature existed.

        Picks transactions at or above AUTO_HOLD_MIN_CATEGORY that are still FLAGGED/COMPLETED, whose
        alert is OPEN, with no investigation case and no challenge yet. Cases already being worked,
        dismissed or confirmed alerts, and frozen transactions are left alone.
        """
        threshold = _MIN_RANK.get(self.settings.auto_hold_min_category)
        if threshold is None:
            return {"eligible": 0, "held": 0, "reason": "AUTO_HOLD_MIN_CATEGORY is OFF"}
        categories = [c for c, rank in _RANK.items() if rank >= threshold]
        rows = self.session.execute(
            select(Transaction, FraudAlert)
            .join(FraudAlert, FraudAlert.transaction_id == Transaction.id)
            .outerjoin(Investigation, Investigation.alert_id == FraudAlert.id)
            .outerjoin(CustomerChallenge, CustomerChallenge.transaction_id == Transaction.id)
            .where(Transaction.risk_category.in_(categories),
                   Transaction.status.in_((TransactionStatus.COMPLETED, TransactionStatus.FLAGGED)),
                   FraudAlert.status == AlertStatus.OPEN, Investigation.id.is_(None), CustomerChallenge.id.is_(None))
            .order_by(Transaction.occurred_at)).all()
        out: dict[str, Any] = {"eligible": len(rows), "held": 0,
                               "customers": len({t.customer_id for t, _ in rows}), "dry_run": dry_run}
        if dry_run:
            return out
        for txn, alert in rows:
            if self.hold(txn, alert, reason="existing alert (applied after the feature was added)",
                         expiry_minutes=expiry_minutes):
                out["held"] += 1
        self.session.flush()
        return out

    def hold(self, txn: Transaction, alert: FraudAlert | None, *, reason: str = "new transaction",
             expiry_minutes: int | None = None) -> CustomerChallenge | None:
        """Called right after a new transaction was scored. Holds it and sends a simulated challenge."""
        if not self.should_hold(txn.risk_category):
            return None
        if txn.status not in (TransactionStatus.COMPLETED, TransactionStatus.FLAGGED):
            return None
        now = self.clock()
        before, txn.status = txn.status.value, TransactionStatus.HELD
        challenge = CustomerChallenge(
            transaction_id=txn.id, customer_id=txn.customer_id, alert_id=alert.id if alert else None,
            channel="IN_APP", message=self._message(txn), status=ChallengeStatus.PENDING,
            expires_at=now + timedelta(minutes=expiry_minutes or self.settings.challenge_expiry_minutes), result={})
        self.session.add(challenge)
        self.session.flush()
        self.audit.record(AuditAction.TRANSACTION_HELD, actor_type="SYSTEM", actor_id=SYSTEM_ACTOR,
                          entity_type="TRANSACTION", entity_id=txn.id,
                          details={"from": before, "to": "HELD", "category": txn.risk_category.value,
                                   "score": txn.risk_score, "rule": f">= {self.settings.auto_hold_min_category}",
                                   "reason": reason, "simulated": True})
        self.audit.record(AuditAction.CUSTOMER_CHALLENGE_SENT, actor_type="SYSTEM", actor_id=SYSTEM_ACTOR,
                          entity_type="CHALLENGE", entity_id=challenge.id,
                          details={"transaction_id": txn.id, "customer_id": txn.customer_id, "channel": "IN_APP",
                                   "expires_at": challenge.expires_at.isoformat(), "simulated": True})
        return challenge

    def _message(self, txn: Transaction) -> str:
        where = ""
        if txn.merchant_id and (m := self.session.get(Merchant, txn.merchant_id)):
            where = f" at {m.name}"
        elif txn.beneficiary_id:
            where = " to a payee"
        card = ""
        if txn.card_id and (c := self.session.get(Card, txn.card_id)):
            card = f" with card {c.masked_pan}"
        place = f" in {txn.city}, {txn.country}" if txn.city else ""
        kind = txn.transaction_type.value.replace("_", " ").lower()
        return (f"Was this you? A {kind} of {txn.amount:,.2f} {txn.currency}{where}{card}{place} "
                f"on {txn.occurred_at:%d %b %Y %H:%M} UTC is on hold. Reply Yes if it was you, or No if it wasn't.")

    # ------------------------------------------------------------------ reads
    def expire_due(self) -> int:
        """Lazy expiry: PENDING challenges past expires_at become EXPIRED (the transaction stays HELD)."""
        now = self.clock()
        due = list(self.session.scalars(select(CustomerChallenge).where(
            CustomerChallenge.status == ChallengeStatus.PENDING, CustomerChallenge.expires_at <= now)))
        for ch in due:
            changed = self.session.execute(
                update(CustomerChallenge).where(CustomerChallenge.id == ch.id,
                                                CustomerChallenge.status == ChallengeStatus.PENDING)
                .values(status=ChallengeStatus.EXPIRED, updated_at=now)
                .execution_options(synchronize_session="fetch")).rowcount
            if changed == 1:
                self.audit.record(AuditAction.CHALLENGE_EXPIRED, actor_type="SYSTEM", actor_id=SYSTEM_ACTOR,
                                  entity_type="CHALLENGE", entity_id=ch.id,
                                  details={"transaction_id": ch.transaction_id, "customer_id": ch.customer_id})
        if due:
            self.session.flush()
        return len(due)

    def _get(self, challenge_id: str) -> CustomerChallenge:
        ch = self.session.get(CustomerChallenge, challenge_id)
        if ch is None:
            raise NotFoundError("Customer challenge", challenge_id)
        return ch

    def list(self, *, status: str | None = None, customer_id: str | None = None, limit: int = 100,
             offset: int = 0) -> dict[str, Any]:
        self.expire_due()
        stmt = select(CustomerChallenge)
        if status:
            stmt = stmt.where(CustomerChallenge.status == status)
        if customer_id:
            stmt = stmt.where(CustomerChallenge.customer_id == customer_id)
        total = int(self.session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
        rows = list(self.session.scalars(stmt.order_by(CustomerChallenge.created_at.desc())
                                         .limit(limit).offset(offset)))
        counts = dict(self.session.execute(select(CustomerChallenge.status, func.count())
                                           .group_by(CustomerChallenge.status)).all())
        return {"items": [self.view(c) for c in rows], "total": total, "limit": limit, "offset": offset,
                "counts": {s.value: int(counts.get(s, 0)) for s in ChallengeStatus}}

    def detail(self, challenge_id: str) -> dict[str, Any]:
        self.expire_due()
        return self.view(self._get(challenge_id))

    def view(self, ch: CustomerChallenge) -> dict[str, Any]:
        txn = self.session.get(Transaction, ch.transaction_id)
        customer = self.session.get(Customer, ch.customer_id)
        alert = self.session.get(FraudAlert, ch.alert_id) if ch.alert_id else None
        return {
            "id": ch.id, "transaction_id": ch.transaction_id, "customer_id": ch.customer_id,
            "customer_name": customer.full_name if customer else None, "alert_id": ch.alert_id,
            "alert_status": alert.status.value if alert else None, "channel": ch.channel, "message": ch.message,
            "status": ch.status.value, "expires_at": ch.expires_at, "answered_at": ch.answered_at,
            "resolved_by_id": ch.resolved_by_id, "resolved_at": ch.resolved_at,
            "resolution_comment": ch.resolution_comment, "result": ch.result or {}, "created_at": ch.created_at,
            "transaction_status": txn.status.value if txn else None,
            "amount": float(txn.amount) if txn else None, "currency": txn.currency if txn else None,
            "transaction_type": txn.transaction_type.value if txn else None,
            "risk_score": txn.risk_score if txn else None,
            "risk_category": txn.risk_category.value if txn and txn.risk_category else None,
            "can_answer": ch.status == ChallengeStatus.PENDING,
            "can_resolve": ch.status in ANALYST_DECIDABLE and txn is not None
            and txn.status == TransactionStatus.HELD,
            "simulated": True,
        }

    # ------------------------------------------------------------------ customer answer (simulator)
    def answer(self, challenge_id: str, answer: Literal["YES", "NO"], *, simulated_by: str | None = None
               ) -> dict[str, Any]:
        self.expire_due()
        ch = self._get(challenge_id)
        if ch.status != ChallengeStatus.PENDING:
            raise ConflictError(f"This confirmation is already {ch.status.value}; it can be answered only once")
        now = self.clock()
        new = ChallengeStatus.CONFIRMED if answer == "YES" else ChallengeStatus.REJECTED
        # Single use: only one answer can flip PENDING (and not yet expired).
        changed = self.session.execute(
            update(CustomerChallenge).where(CustomerChallenge.id == ch.id,
                                            CustomerChallenge.status == ChallengeStatus.PENDING,
                                            CustomerChallenge.expires_at > now)
            .values(status=new, answered_at=now, updated_at=now)
            .execution_options(synchronize_session="fetch")).rowcount
        if changed != 1:
            raise ConflictError("This confirmation was already answered or has expired")
        self.session.refresh(ch)
        if new == ChallengeStatus.CONFIRMED:
            self._genuine(ch, simulated_by)
            self.session.commit()
        else:
            self._fraud(ch, simulated_by)
        return self.view(self._get(ch.id))

    def _genuine(self, ch: CustomerChallenge, simulated_by: str | None) -> None:
        txn = self.session.get(Transaction, ch.transaction_id)
        result: dict[str, Any] = {"answer": "YES"}
        if txn is not None and txn.status == TransactionStatus.HELD:
            txn.status = TransactionStatus.FLAGGED
            result["transaction_status"] = {"from": "HELD", "to": "FLAGGED"}
        alert = self.session.get(FraudAlert, ch.alert_id) if ch.alert_id else None
        case = (self.session.scalar(select(Investigation).where(Investigation.alert_id == alert.id))
                if alert is not None else None)
        if case is not None and case.status != InvestigationStatus.CLOSED:
            # An analyst is working this alert: keep the alert as it is and tell the case instead.
            self._case_note(case, ch, "Customer answered 'Yes, it was me' to the simulated in-app confirmation. "
                                      "The payment was released; close the case if nothing else is suspicious.",
                            "Customer confirmed the transaction")
            result["case_note"] = case.case_number
            alert = None
        if alert is not None and alert.status in (AlertStatus.OPEN, AlertStatus.UNDER_INVESTIGATION):
            before, alert.status = alert.status.value, AlertStatus.DISMISSED
            result["alert_status"] = {"from": before, "to": "DISMISSED"}
            self.audit.record(AuditAction.ALERT_STATUS_CHANGED, actor_type="SYSTEM", actor_id=SYSTEM_ACTOR,
                              entity_type="ALERT", entity_id=alert.id,
                              details={"from": before, "to": "DISMISSED", "transaction_id": alert.transaction_id,
                                       "comment": "Customer confirmed the transaction (simulated in-app challenge)"})
        ch.result = result
        self.audit.record(AuditAction.CUSTOMER_CONFIRMED_GENUINE, actor_type="SYSTEM", actor_id=SYSTEM_ACTOR,
                          entity_type="CHALLENGE", entity_id=ch.id,
                          details={"transaction_id": ch.transaction_id, "customer_id": ch.customer_id,
                                   "simulated_by": simulated_by, **result})

    def _fraud(self, ch: CustomerChallenge, simulated_by: str | None) -> None:
        from services.approval_service import ApprovalService  # local: avoids an import cycle

        txn = self.session.get(Transaction, ch.transaction_id) or _missing("Transaction", ch.transaction_id)
        alert = self.session.get(FraudAlert, ch.alert_id) if ch.alert_id else None
        inv = self._open_case(ch, alert) if alert is not None else None
        actions: list[tuple[ApprovalActionType, str, str]] = [
            (ApprovalActionType.FREEZE_TRANSACTION, "TRANSACTION", txn.id)]
        if txn.card_id:
            actions.append((ApprovalActionType.BLOCK_CARD, "CARD", txn.card_id))
        elif txn.beneficiary_id:
            actions.append((ApprovalActionType.BLOCK_BENEFICIARY, "BENEFICIARY", txn.beneficiary_id))
        now = self.clock()
        approvals = []
        for action, target_type, target_id in actions:
            a = ApprovalRequest(
                investigation_id=inv.id if inv else None, action_type=action, target_entity_type=target_type,
                target_entity_id=target_id, status=ApprovalStatus.APPROVED,
                action_details={"transaction_id": txn.id, "risk_score": txn.risk_score, "challenge_id": ch.id,
                                "proposed_by": "customer", "simulated": True},
                justification="Customer answered 'No, it wasn't me' to the simulated in-app confirmation.",
                requested_by=f"customer:{ch.customer_id}"[:64], requested_by_user_id=None, decided_by_id=None,
                decided_at=now, decision_comment="Authorised by the customer (simulated in-app confirmation)",
                idempotency_key=hashlib.sha256(f"challenge:{ch.id}:{action.value}:{target_id}".encode()).hexdigest())
            self.session.add(a)
            approvals.append(a)
        self.session.flush()
        approval_ids = [a.id for a in approvals]
        self.audit.record(AuditAction.CUSTOMER_REPORTED_FRAUD, actor_type="SYSTEM", actor_id=SYSTEM_ACTOR,
                          entity_type="CHALLENGE", entity_id=ch.id,
                          details={"transaction_id": txn.id, "customer_id": ch.customer_id,
                                   "investigation_id": inv.id if inv else None, "approvals": approval_ids,
                                   "simulated_by": simulated_by})
        ch.result = {"answer": "NO", "investigation_id": inv.id if inv else None,
                     "case_number": inv.case_number if inv else None, "approvals": approval_ids}
        self.session.commit()  # the customer's answer stands even if an action fails below

        approver = customer_principal(ch.customer_id)
        service = ApprovalService(self.session, self.settings, self.policy)
        executed = []
        for approval_id in approval_ids:
            view = service.execute(approver, approval_id, raise_on_error=False)
            executed.append({"id": approval_id, "action": view["action_type"], "status": view["status"],
                             "error": view["execution_error"]})
        ch = self._get(ch.id)
        txn = self.session.get(Transaction, ch.transaction_id)
        ch.result = {**(ch.result or {}), "actions": executed, "transaction_status": txn.status.value if txn else None}
        self.session.commit()
        failed = [e for e in executed if e["status"] != ApprovalStatus.EXECUTED.value]
        if failed:
            logger.warning("Customer-authorised action failed", extra={"challenge_id": ch.id, "failed": len(failed)})

    def _case_note(self, inv: Investigation, ch: CustomerChallenge, text: str, title: str) -> None:
        note = {"id": str(uuid.uuid4()), "author_id": SYSTEM_ACTOR, "author": "customer confirmation",
                "at": self.clock().isoformat(), "text": text}
        inv.analyst_notes = [*(inv.analyst_notes or []), note]
        self.session.add(InvestigationEvidence(investigation_id=inv.id, evidence_type=EvidenceType.NOTE,
                                               source="customer-confirmation", title=title,
                                               content={"note_id": note["id"], "text": text, "challenge_id": ch.id}))
        self.audit.record(AuditAction.INVESTIGATION_NOTE_ADDED, actor_type="SYSTEM", actor_id=SYSTEM_ACTOR,
                          entity_type="INVESTIGATION", entity_id=inv.id,
                          details={"note_id": note["id"], "chars": len(text), "source": "customer confirmation"})

    def _open_case(self, ch: CustomerChallenge, alert: FraudAlert) -> Investigation:
        inv = self.session.scalar(select(Investigation).where(Investigation.alert_id == alert.id))
        note = {"id": str(uuid.uuid4()), "author_id": SYSTEM_ACTOR, "author": "customer confirmation",
                "at": self.clock().isoformat(),
                "text": "Customer answered 'No, it wasn't me' to the simulated in-app confirmation. "
                        "Transaction freeze and card/payee block were authorised by the customer."}
        if inv is None:
            inv = Investigation(case_number=f"INV-{self.clock():%Y%m%d}-{uuid.uuid4().hex[:6].upper()}",
                                alert_id=alert.id, status=InvestigationStatus.OPEN, summary="", report={}, state={},
                                analyst_notes=[], run_status="PENDING", run_count=0)
            self.session.add(inv)
            self.session.flush()
            self.audit.record(AuditAction.INVESTIGATION_STARTED, actor_type="SYSTEM", actor_id=SYSTEM_ACTOR,
                              entity_type="INVESTIGATION", entity_id=inv.id,
                              details={"alert_id": alert.id, "reason": "customer reported fraud", "agent_run": False})
        inv.analyst_notes = [*(inv.analyst_notes or []), note]
        self.session.add(InvestigationEvidence(investigation_id=inv.id, evidence_type=EvidenceType.NOTE,
                                               source="customer-confirmation", title="Customer reported fraud",
                                               content={"note_id": note["id"], "text": note["text"],
                                                        "challenge_id": ch.id}))
        if alert.status == AlertStatus.OPEN:
            alert.status = AlertStatus.UNDER_INVESTIGATION
            self.audit.record(AuditAction.ALERT_STATUS_CHANGED, actor_type="SYSTEM", actor_id=SYSTEM_ACTOR,
                              entity_type="ALERT", entity_id=alert.id,
                              details={"from": "OPEN", "to": "UNDER_INVESTIGATION",
                                       "transaction_id": alert.transaction_id,
                                       "comment": "Customer reported fraud (simulated in-app challenge)"})
        self.session.flush()
        return inv

    # ------------------------------------------------------------------ analyst
    def resolve(self, actor: Principal, challenge_id: str, decision: Literal["RELEASE", "KEEP"],
                comment: str) -> dict[str, Any]:
        comment = (comment or "").strip()
        if len(comment) < 5:
            raise BusinessRuleError("A comment of at least 5 characters is required")
        self.expire_due()
        ch = self._get(challenge_id)
        if ch.status not in ANALYST_DECIDABLE:
            raise ConflictError(f"This hold is already {ch.status.value}")
        txn = self.session.get(Transaction, ch.transaction_id) or _missing("Transaction", ch.transaction_id)
        if txn.status != TransactionStatus.HELD:
            raise ConflictError(f"The transaction is {txn.status.value}, not HELD")
        now = self.clock()
        new = ChallengeStatus.RELEASED if decision == "RELEASE" else ChallengeStatus.KEPT
        changed = self.session.execute(
            update(CustomerChallenge).where(CustomerChallenge.id == ch.id,
                                            CustomerChallenge.status.in_(ANALYST_DECIDABLE))
            .values(status=new, resolved_by_id=actor.user_id, resolved_at=now, resolution_comment=comment[:2000],
                    updated_at=now)
            .execution_options(synchronize_session="fetch")).rowcount
        if changed != 1:
            raise ConflictError("This hold was decided by someone else")
        self.session.refresh(ch)
        if new == ChallengeStatus.RELEASED:
            txn.status = TransactionStatus.FLAGGED
        ch.result = {**(ch.result or {}), "analyst_decision": decision, "transaction_status": txn.status.value}
        self.audit.record(AuditAction.HOLD_RELEASED if new == ChallengeStatus.RELEASED else AuditAction.HOLD_KEPT,
                          actor_id=actor.user_id, entity_type="CHALLENGE", entity_id=ch.id,
                          details={"transaction_id": txn.id, "transaction_status": txn.status.value,
                                   "comment": comment})
        self.session.flush()
        return self.view(ch)


def _missing(entity: str, ident: str):  # type: ignore[no-untyped-def]
    raise NotFoundError(entity, ident)

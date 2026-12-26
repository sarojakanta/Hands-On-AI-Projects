"""Investigation use cases and the background runner for agent workflows.

Runs are started by an API call and executed in the background, because a full run with a
local LLM takes minutes. Progress is visible through the committed ``AgentExecution`` rows.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.logging_config import get_logger
from database.session import get_session_factory
from llm.manager import LLMManager
from models.auth import User
from models.banking import Transaction
from models.enums import AlertStatus, EvidenceType, InvestigationStatus
from models.fraud import AgentExecution, ApprovalRequest, FraudAlert, Investigation, InvestigationEvidence
from orchestration.context import RunContext
from orchestration.graph import InvestigationOrchestrator, finalize
from rag.index import KnowledgeIndex
from security.audit import AuditAction, AuditService
from security.permissions import P
from security.policy_engine import PolicyEnforcementEngine
from security.principal import Principal
from services.confirmation_service import confirmation_summary
from services.errors import BusinessRuleError, ConflictError, NotFoundError, RateLimitedError
from services.risk_service import ModelRegistry

logger = get_logger(__name__)


def _utcnow() -> datetime:
    return datetime.now(UTC)


class RunSlots:
    """Caps concurrent agent runs (each one keeps the local LLM busy for minutes)."""

    def __init__(self, limit: int) -> None:
        self._sem = threading.BoundedSemaphore(limit)
        self.limit = limit

    def try_acquire(self) -> bool:
        return self._sem.acquire(blocking=False)

    def release(self) -> None:
        try:
            self._sem.release()
        except ValueError:  # pragma: no cover - released more than acquired
            logger.error("Run slot released twice")


class InvestigationRunner:
    """Process-wide: owns the compiled graph and the dependencies agents need."""

    def __init__(self, settings: Settings, llm: LLMManager, knowledge_index: KnowledgeIndex,
                 model_registry: ModelRegistry, policy: PolicyEnforcementEngine,
                 orchestrator: InvestigationOrchestrator | None = None) -> None:
        self.settings = settings
        self.llm = llm
        self.knowledge_index = knowledge_index
        self.model_registry = model_registry
        self.policy = policy
        self.orchestrator = orchestrator or InvestigationOrchestrator()
        self.slots = RunSlots(settings.max_concurrent_investigations)

    @staticmethod
    def _principal(session: Session, user_id: str) -> Principal | None:
        user = session.get(User, user_id)
        if user is None or not user.is_active:
            return None
        return Principal(user.id, user.username, frozenset(user.role_names), frozenset(user.permission_codes))

    def execute(self, investigation_id: str, user_id: str) -> None:
        """Background entry point. Always releases the slot and always leaves a final run status."""
        session = get_session_factory()()
        try:
            inv = session.get(Investigation, investigation_id)
            if inv is None:
                return
            principal = self._principal(session, user_id)
            if principal is None or P.INVESTIGATIONS_RUN not in principal.permissions:
                inv.run_status, inv.run_error = "FAILED", "Starting user is no longer active or authorised"
                inv.run_finished_at = _utcnow()
                session.commit()
                return
            transaction_id = inv.alert.transaction_id
            ctx = RunContext(session=session, settings=self.settings, principal=principal, policy=self.policy,
                             llm=self.llm, knowledge_index=self.knowledge_index, model_registry=self.model_registry,
                             investigation_id=inv.id, run_number=inv.run_count,
                             deadline=time.monotonic() + self.settings.investigation_deadline_seconds)
            final = self.orchestrator.run(ctx, transaction_id)
            inv = session.get(Investigation, investigation_id)
            finalize(session, inv, final)
            AuditService(session).record(AuditAction.INVESTIGATION_COMPLETED, actor_id=principal.user_id,
                                         entity_type="INVESTIGATION", entity_id=inv.id,
                                         details={"run": inv.run_count, "run_status": inv.run_status,
                                                  "completed": final.get("completed"), "failed": final.get("failed"),
                                                  "skipped": final.get("skipped")})
            session.commit()
        except Exception as exc:
            logger.exception("Investigation run crashed", extra={"investigation_id": investigation_id})
            session.rollback()
            inv = session.get(Investigation, investigation_id)
            if inv is not None:
                inv.run_status, inv.run_error = "FAILED", f"{type(exc).__name__}: run aborted"
                inv.run_finished_at = _utcnow()
                session.commit()
        finally:
            session.close()
            self.slots.release()


class InvestigationService:
    def __init__(self, session: Session, settings: Settings, runner: InvestigationRunner,
                 clock: Callable[[], datetime] = _utcnow) -> None:
        self.session = session
        self.settings = settings
        self.runner = runner
        self.clock = clock
        self.audit = AuditService(session)

    # ------------------------------------------------------------- access
    @staticmethod
    def _can_read_all(p: Principal) -> bool:
        return P.INVESTIGATIONS_READ in p.permissions

    def _get(self, principal: Principal, investigation_id: str) -> Investigation:
        inv = self.session.get(Investigation, investigation_id)
        if inv is None:
            raise NotFoundError("Investigation", investigation_id)
        if not self._can_read_all(principal):
            if P.INVESTIGATIONS_READ_ASSIGNED not in principal.permissions or inv.assigned_to_id != principal.user_id:
                # Same answer as "missing", so investigators cannot probe other case ids.
                raise NotFoundError("Investigation", investigation_id)
        return inv

    def _is_stale(self, inv: Investigation) -> bool:
        if inv.run_started_at is None:
            return True
        limit = timedelta(seconds=self.settings.investigation_deadline_seconds + 120)
        return self.clock() - inv.run_started_at > limit

    # -------------------------------------------------------------- start
    def start(self, actor: Principal, alert_id: str) -> Investigation:
        alert = self.session.get(FraudAlert, alert_id)
        if alert is None:
            raise NotFoundError("Alert", alert_id)
        inv = self.session.scalar(select(Investigation).where(Investigation.alert_id == alert.id))
        if inv is None:
            inv = Investigation(case_number=f"INV-{self.clock():%Y%m%d}-{uuid.uuid4().hex[:6].upper()}",
                                alert_id=alert.id, status=InvestigationStatus.OPEN, summary="", report={}, state={},
                                analyst_notes=[], run_status="PENDING", run_count=0)
            self.session.add(inv)
            self.session.flush()
        return self._launch(actor, inv)

    def rerun(self, actor: Principal, investigation_id: str) -> Investigation:
        return self._launch(actor, self._get(actor, investigation_id))

    def _launch(self, actor: Principal, inv: Investigation) -> Investigation:
        if inv.status == InvestigationStatus.CLOSED:
            raise BusinessRuleError("Closed investigations cannot be re-run")
        if inv.run_status == "RUNNING" and not self._is_stale(inv):
            raise ConflictError("An agent run is already in progress for this investigation")
        if not self.runner.slots.try_acquire():
            raise RateLimitedError(30)
        try:
            inv.run_status, inv.run_error = "RUNNING", None
            inv.run_count += 1
            inv.run_started_at, inv.run_finished_at = self.clock(), None
            inv.started_by_id = actor.user_id
            if inv.status == InvestigationStatus.OPEN:
                inv.status = InvestigationStatus.IN_PROGRESS
            alert = inv.alert
            if alert.status == AlertStatus.OPEN:
                alert.status = AlertStatus.UNDER_INVESTIGATION
                self.audit.record(AuditAction.ALERT_STATUS_CHANGED, actor_id=actor.user_id, entity_type="ALERT",
                                  entity_id=alert.id, details={"from": "OPEN", "to": "UNDER_INVESTIGATION",
                                                               "comment": f"Agent investigation {inv.case_number}"})
            self.audit.record(AuditAction.INVESTIGATION_STARTED, actor_id=actor.user_id, entity_type="INVESTIGATION",
                              entity_id=inv.id, details={"case_number": inv.case_number, "run": inv.run_count,
                                                         "alert_id": alert.id})
            self.session.commit()
        except Exception:
            self.session.rollback()
            self.runner.slots.release()
            raise
        return inv

    # -------------------------------------------------------------- reads
    def list(self, principal: Principal, *, status: str | None, limit: int, offset: int) -> dict[str, Any]:
        stmt = select(Investigation, FraudAlert, Transaction).join(FraudAlert, FraudAlert.id == Investigation.alert_id) \
            .join(Transaction, Transaction.id == FraudAlert.transaction_id)
        if not self._can_read_all(principal):
            stmt = stmt.where(Investigation.assigned_to_id == principal.user_id)
        if status:
            stmt = stmt.where(or_(Investigation.status == status, Investigation.run_status == status))
        total = int(self.session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
        rows = self.session.execute(stmt.order_by(Investigation.updated_at.desc()).limit(limit).offset(offset)).all()
        items = [{"id": i.id, "case_number": i.case_number, "status": i.status.value, "run_status": i.run_status,
                  "run_count": i.run_count, "alert_id": a.id, "transaction_id": t.id, "customer_id": t.customer_id,
                  "amount": float(t.amount), "risk_score": a.risk_score, "risk_category": a.risk_category.value,
                  "assigned_to_id": i.assigned_to_id, "summary": (i.summary or "")[:300],
                  "updated_at": i.updated_at.isoformat()} for i, a, t in rows]
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def detail(self, principal: Principal, investigation_id: str) -> dict[str, Any]:
        inv = self._get(principal, investigation_id)
        alert = inv.alert
        executions = self.session.scalars(select(AgentExecution).where(AgentExecution.investigation_id == inv.id)
                                          .order_by(AgentExecution.run_number.desc(), AgentExecution.started_at))
        evidence = self.session.scalars(select(InvestigationEvidence)
                                        .where(InvestigationEvidence.investigation_id == inv.id)
                                        .order_by(InvestigationEvidence.created_at))
        approvals = self.session.scalars(select(ApprovalRequest).where(ApprovalRequest.investigation_id == inv.id)
                                         .order_by(ApprovalRequest.created_at))
        return {
            "id": inv.id, "case_number": inv.case_number, "status": inv.status.value, "run_status": inv.run_status,
            "run_count": inv.run_count, "run_started_at": inv.run_started_at, "run_finished_at": inv.run_finished_at,
            "run_error": inv.run_error, "assigned_to_id": inv.assigned_to_id, "started_by_id": inv.started_by_id,
            "outcome": inv.outcome, "closed_at": inv.closed_at,
            "alert": {"id": alert.id, "transaction_id": alert.transaction_id, "risk_score": alert.risk_score,
                      "risk_category": alert.risk_category.value, "status": alert.status.value},
            "customer_confirmation": confirmation_summary(self.session, alert.transaction_id),
            "summary": inv.summary, "report": inv.report, "state": inv.state, "notes": inv.analyst_notes,
            "executions": [execution_view(e) for e in executions],
            "evidence": [{"id": e.id, "type": e.evidence_type.value, "source": e.source, "title": e.title,
                          "content": e.content, "document_version_id": e.document_version_id,
                          "created_at": e.created_at} for e in evidence],
            "approval_requests": [{"id": a.id, "action_type": a.action_type.value, "target_type": a.target_entity_type,
                                   "target_id": a.target_entity_id, "status": a.status.value,
                                   "justification": a.justification, "requested_by": a.requested_by,
                                   "created_at": a.created_at} for a in approvals],
        }

    def recent_executions(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self.session.execute(
            select(AgentExecution, Investigation.case_number).join(Investigation)
            .order_by(AgentExecution.started_at.desc()).limit(limit)).all()
        return [execution_view(e) | {"case_number": case} for e, case in rows]

    # ------------------------------------------------------------- writes
    def add_note(self, principal: Principal, investigation_id: str, text: str) -> dict[str, Any]:
        inv = self._get(principal, investigation_id)
        note = {"id": str(uuid.uuid4()), "author_id": principal.user_id, "author": principal.username,
                "at": self.clock().isoformat(), "text": text.strip()}
        inv.analyst_notes = [*(inv.analyst_notes or []), note]
        self.session.add(InvestigationEvidence(investigation_id=inv.id, evidence_type=EvidenceType.NOTE,
                                               source=f"user:{principal.username}"[:128], title="Analyst note",
                                               content={"note_id": note["id"], "text": note["text"]}))
        self.audit.record(AuditAction.INVESTIGATION_NOTE_ADDED, actor_id=principal.user_id,
                          entity_type="INVESTIGATION", entity_id=inv.id, details={"note_id": note["id"],
                                                                                  "chars": len(note["text"])})
        self.session.flush()
        return note

    def assign(self, actor: Principal, investigation_id: str, user_id: str | None) -> Investigation:
        inv = self._get(actor, investigation_id)
        if user_id is not None:
            user = self.session.get(User, user_id)
            if user is None or not user.is_active:
                raise BusinessRuleError("Assignee not found or inactive")
            if not {P.INVESTIGATIONS_READ, P.INVESTIGATIONS_READ_ASSIGNED} & user.permission_codes:
                raise BusinessRuleError("Assignee has no investigation permissions")
        previous = inv.assigned_to_id
        inv.assigned_to_id = user_id
        self.audit.record(AuditAction.INVESTIGATION_ASSIGNED, actor_id=actor.user_id, entity_type="INVESTIGATION",
                          entity_id=inv.id, details={"from": previous, "to": user_id})
        self.session.flush()
        return inv


def execution_view(e: AgentExecution) -> dict[str, Any]:
    return {"id": e.id, "agent": e.agent_name, "run": e.run_number, "attempt": e.attempt, "status": e.status.value,
            "started_at": e.started_at, "finished_at": e.finished_at, "duration_ms": e.duration_ms,
            "llm_provider": e.llm_provider, "llm_model": e.llm_model, "input_tokens": e.input_tokens,
            "output_tokens": e.output_tokens, "is_mock": e.is_mock, "error": e.error, "findings": e.findings}

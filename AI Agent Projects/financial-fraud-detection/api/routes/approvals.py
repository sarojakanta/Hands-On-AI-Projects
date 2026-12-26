"""Human approval queue (simulated execution) and the audit log viewer."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from api.deps import ApprovalServiceDep, SessionDep, require, require_any
from models.enums import ApprovalActionType, ApprovalStatus
from models.system import AuditLog
from security.permissions import P
from security.principal import Principal

router = APIRouter(tags=["approvals"])
Reader = Annotated[Principal, Depends(require(P.APPROVALS_READ))]
Decider = Annotated[Principal, Depends(require(P.APPROVALS_DECIDE))]
Proposer = Annotated[Principal, Depends(require(P.INVESTIGATIONS_RECOMMEND))]
Auditor = Annotated[Principal, Depends(require(P.AUDIT_READ))]
CaseReader = Annotated[Principal, Depends(require_any(P.INVESTIGATIONS_READ, P.INVESTIGATIONS_READ_ASSIGNED))]
Uuid = Annotated[str, Path(min_length=36, max_length=36, pattern=r"^[0-9a-f\-]{36}$")]
ProposableAction = Literal["FREEZE_TRANSACTION", "BLOCK_CARD", "BLOCK_BENEFICIARY", "BLOCK_ACCOUNT"]


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["APPROVE", "REJECT"]
    comment: str = Field(min_length=5, max_length=2000)


class ProposalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action_type: ProposableAction
    justification: str = Field(min_length=5, max_length=2000)


class CloseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    outcome: Literal["CONFIRMED_FRAUD", "FALSE_POSITIVE"]
    comment: str = Field(min_length=5, max_length=2000)


# ------------------------------------------------------------------ approvals
@router.get("/approvals")
def list_approvals(_: Reader, service: ApprovalServiceDep,
                   status: Annotated[ApprovalStatus | None, Query()] = None,
                   action_type: Annotated[ApprovalActionType | None, Query()] = None,
                   investigation_id: Annotated[str | None, Query(pattern=r"^[0-9a-f\-]{36}$")] = None,
                   limit: Annotated[int, Query(ge=1, le=200)] = 50,
                   offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    return service.list(status=status.value if status else None, action_type=action_type.value if action_type else None,
                        investigation_id=investigation_id, limit=limit, offset=offset)


@router.get("/approvals/{approval_id}")
def get_approval(approval_id: Uuid, user: Reader, service: ApprovalServiceDep) -> dict[str, Any]:
    """Request with case context, the target's current state and whether *you* may decide it."""
    return service.detail(user, approval_id)


@router.post("/approvals/{approval_id}/decision")
def decide(approval_id: Uuid, body: DecisionRequest, actor: Decider, service: ApprovalServiceDep) -> dict[str, Any]:
    """Approve (then the simulated action executes) or reject. 409 if already decided; 403 under the
    four-eyes rule. If execution fails the request stays APPROVED with ``execution_error``."""
    return service.decide(actor, approval_id, body.decision, body.comment)


@router.post("/approvals/{approval_id}/execute")
def execute(approval_id: Uuid, actor: Decider, service: ApprovalServiceDep) -> dict[str, Any]:
    """Retry the simulated execution of an APPROVED request. 409 if it already ran."""
    return service.execute(actor, approval_id)


# ------------------------------------------------------------------ investigation actions
@router.post("/investigations/{investigation_id}/actions", status_code=201)
def propose_action(investigation_id: Uuid, body: ProposalRequest, actor: Proposer,
                   service: ApprovalServiceDep) -> dict[str, Any]:
    """Propose a restrictive action yourself. The target is taken from the alerted transaction."""
    return service.view(service.propose(actor, investigation_id, ApprovalActionType(body.action_type),
                                        body.justification))


@router.post("/investigations/{investigation_id}/close-request", status_code=201)
def request_close(investigation_id: Uuid, body: CloseRequest, actor: Proposer,
                  service: ApprovalServiceDep) -> dict[str, Any]:
    """Ask for the case to be closed with an outcome; another user approves it (four-eyes)."""
    return service.view(service.request_close(actor, investigation_id, body.outcome, body.comment))


@router.get("/investigations/{investigation_id}/history")
def investigation_history(investigation_id: Uuid, user: CaseReader, service: ApprovalServiceDep) -> list[dict[str, Any]]:
    """Lifecycle events for one case (start, notes, assignment, requests, decisions, executions, close).
    Investigators see it only for cases assigned to them (404 otherwise)."""
    return service.history(service.investigation_for(user, investigation_id))


# ------------------------------------------------------------------ audit log
@router.get("/audit")
def audit_log(_: Auditor, session: SessionDep,
              action: Annotated[str | None, Query(max_length=64, pattern=r"^[A-Z_]+$")] = None,
              actor_id: Annotated[str | None, Query(max_length=64)] = None,
              entity_type: Annotated[str | None, Query(max_length=32)] = None,
              entity_id: Annotated[str | None, Query(max_length=64)] = None,
              outcome: Annotated[str | None, Query(max_length=16)] = None,
              since: datetime | None = None, until: datetime | None = None,
              limit: Annotated[int, Query(ge=1, le=500)] = 100,
              offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    """Audit events, newest first. Details never contain passwords, tokens or query text."""
    stmt = select(AuditLog)
    for column, value in ((AuditLog.action, action), (AuditLog.actor_id, actor_id),
                          (AuditLog.entity_type, entity_type), (AuditLog.entity_id, entity_id),
                          (AuditLog.outcome, outcome)):
        if value:
            stmt = stmt.where(column == value)
    if since:
        stmt = stmt.where(AuditLog.occurred_at >= since)
    if until:
        stmt = stmt.where(AuditLog.occurred_at <= until)
    total = int(session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    rows = session.scalars(stmt.order_by(AuditLog.occurred_at.desc()).limit(limit).offset(offset))
    return {"items": [{"id": r.id, "at": r.occurred_at, "action": r.action, "actor_type": r.actor_type,
                       "actor_id": r.actor_id, "outcome": r.outcome, "entity_type": r.entity_type,
                       "entity_id": r.entity_id, "ip_address": r.ip_address, "details": r.details} for r in rows],
            "total": total, "limit": limit, "offset": offset}


@router.get("/audit/actions")
def audit_actions(_: Auditor, session: SessionDep) -> list[str]:
    return sorted(session.scalars(select(AuditLog.action).distinct()))

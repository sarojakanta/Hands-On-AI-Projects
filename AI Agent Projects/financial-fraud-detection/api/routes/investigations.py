"""Agent investigations and agent monitoring.

Starting a run returns 202 immediately; the LangGraph workflow runs in the background and its
progress is visible in ``executions`` (one row per agent attempt).
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, Path, Query, status
from pydantic import BaseModel, ConfigDict, Field

from api.deps import InvestigationRunnerDep, InvestigationServiceDep, require, require_any
from security.permissions import P
from security.principal import Principal

router = APIRouter(tags=["investigations"])
Runner = Annotated[Principal, Depends(require(P.INVESTIGATIONS_RUN))]
Reader = Annotated[Principal, Depends(require_any(P.INVESTIGATIONS_READ, P.INVESTIGATIONS_READ_ASSIGNED))]
Noter = Annotated[Principal, Depends(require(P.INVESTIGATIONS_NOTE))]
AllReader = Annotated[Principal, Depends(require(P.INVESTIGATIONS_READ))]
Uuid = Annotated[str, Path(min_length=36, max_length=36, pattern=r"^[0-9a-f\-]{36}$")]


class StartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    alert_id: str = Field(min_length=36, max_length=36, pattern=r"^[0-9a-f\-]{36}$")


class NoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=3, max_length=4000)


class AssignRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: str | None = Field(default=None, min_length=36, max_length=36, pattern=r"^[0-9a-f\-]{36}$")


def _accepted(inv: Any) -> dict[str, Any]:
    return {"id": inv.id, "case_number": inv.case_number, "status": inv.status.value, "run_status": inv.run_status,
            "run_count": inv.run_count}


@router.post("/investigations", status_code=status.HTTP_202_ACCEPTED)
def start_investigation(body: StartRequest, actor: Runner, service: InvestigationServiceDep,
                        runner: InvestigationRunnerDep, background: BackgroundTasks) -> dict[str, Any]:
    """Start (or re-run) the multi-agent investigation for an alert. 429 when too many runs are active."""
    inv = service.start(actor, body.alert_id)
    background.add_task(runner.execute, inv.id, actor.user_id)
    return _accepted(inv)


@router.post("/investigations/{investigation_id}/rerun", status_code=status.HTTP_202_ACCEPTED)
def rerun_investigation(investigation_id: Uuid, actor: Runner, service: InvestigationServiceDep,
                        runner: InvestigationRunnerDep, background: BackgroundTasks) -> dict[str, Any]:
    inv = service.rerun(actor, investigation_id)
    background.add_task(runner.execute, inv.id, actor.user_id)
    return _accepted(inv)


@router.get("/investigations")
def list_investigations(user: Reader, service: InvestigationServiceDep,
                        status_filter: Annotated[str | None, Query(alias="status", pattern=r"^[A-Z_]{3,20}$")] = None,
                        limit: Annotated[int, Query(ge=1, le=200)] = 50,
                        offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    """Investigators see only cases assigned to them."""
    return service.list(user, status=status_filter, limit=limit, offset=offset)


@router.get("/investigations/{investigation_id}")
def get_investigation(investigation_id: Uuid, user: Reader, service: InvestigationServiceDep) -> dict[str, Any]:
    return service.detail(user, investigation_id)


@router.post("/investigations/{investigation_id}/notes", status_code=status.HTTP_201_CREATED)
def add_note(investigation_id: Uuid, body: NoteRequest, user: Noter, service: InvestigationServiceDep) -> dict[str, Any]:
    return service.add_note(user, investigation_id, body.text)


@router.put("/investigations/{investigation_id}/assignee")
def assign(investigation_id: Uuid, body: AssignRequest, actor: Runner, service: InvestigationServiceDep) -> dict[str, Any]:
    inv = service.assign(actor, investigation_id, body.user_id)
    return {"id": inv.id, "assigned_to_id": inv.assigned_to_id}


@router.get("/agents/executions")
def agent_executions(user: AllReader, service: InvestigationServiceDep,
                     limit: Annotated[int, Query(ge=1, le=500)] = 100) -> list[dict[str, Any]]:
    """Agent monitoring: status, duration, provider/model, tokens and errors of recent agent runs."""
    return service.recent_executions(limit)

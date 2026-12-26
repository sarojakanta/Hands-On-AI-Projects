"""Housekeeping run at API startup and from the CLI.

* ``cleanup_tokens``: deletes refresh tokens that expired more than ``retention`` ago (revoked rows are
  kept until then, because a rotated token that comes back must still be recognised as reuse), and
  denylisted access tokens whose JWT has expired anyway.
* ``prune_rate_limits``: drops counter windows that can no longer affect a decision.
* ``recover_interrupted_runs``: agent runs execute in a background thread of the API process; if the
  process stops, the run stays RUNNING forever. At startup nothing can still be running in *this*
  process, so such runs are marked FAILED and can be re-run or closed. (With several API processes
  set ``RECOVER_RUNS_ON_STARTUP=false``: one process cannot see another's threads.)
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.logging_config import get_logger
from models.auth import RefreshToken, RevokedAccessToken
from models.enums import AgentExecutionStatus
from models.fraud import AgentExecution, Investigation
from models.system import RateLimitCounter
from security.audit import AuditAction, AuditService

logger = get_logger(__name__)
INTERRUPTED = "Interrupted: the API stopped during this run. Re-run the agents."


def cleanup_tokens(session: Session, *, retention_days: int, now: datetime | None = None) -> dict[str, int]:
    now = now or datetime.now(UTC)
    refresh = session.execute(delete(RefreshToken).where(
        RefreshToken.expires_at < now - timedelta(days=retention_days))).rowcount
    access = session.execute(delete(RevokedAccessToken).where(RevokedAccessToken.expires_at < now)).rowcount
    return {"refresh_tokens_deleted": int(refresh or 0), "revoked_access_tokens_deleted": int(access or 0)}


def prune_rate_limits(session: Session, *, window_seconds: float = 60.0, now: float | None = None) -> int:
    current = int((now if now is not None else time.time()) // window_seconds)
    return int(session.execute(delete(RateLimitCounter).where(RateLimitCounter.window < current - 1)).rowcount or 0)


def recover_interrupted_runs(session: Session, *, now: datetime | None = None) -> list[str]:
    now = now or datetime.now(UTC)
    stuck = list(session.scalars(select(Investigation).where(Investigation.run_status == "RUNNING")))
    for inv in stuck:
        inv.run_status, inv.run_error, inv.run_finished_at = "FAILED", INTERRUPTED, now
        for e in session.scalars(select(AgentExecution).where(AgentExecution.investigation_id == inv.id,
                                                              AgentExecution.status == AgentExecutionStatus.RUNNING)):
            e.status, e.error, e.finished_at = AgentExecutionStatus.FAILED, "interrupted", now
        AuditService(session).record(AuditAction.INVESTIGATION_RUN_INTERRUPTED, actor_type="SYSTEM",
                                     entity_type="INVESTIGATION", entity_id=inv.id,
                                     details={"run": inv.run_count, "started_at": inv.run_started_at})
    return [inv.case_number for inv in stuck]


def startup_maintenance(session: Session, *, retention_days: int, recover_runs: bool) -> dict[str, Any]:
    result: dict[str, Any] = cleanup_tokens(session, retention_days=retention_days)
    result["rate_limit_windows_deleted"] = prune_rate_limits(session)
    result["interrupted_runs"] = recover_interrupted_runs(session) if recover_runs else []
    session.commit()
    return result

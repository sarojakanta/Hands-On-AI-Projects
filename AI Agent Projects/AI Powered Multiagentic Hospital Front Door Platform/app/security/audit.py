"""Audit trail. Writes in its own transaction so denials are recorded even when the caller rolls back.

Details are passed through :func:`mask_mapping`, so contact identifiers never reach the audit table.
"""
import json
from typing import Any

from app.core.logging import get_logger
from app.database.session import session_scope
from app.models import AuditLog
from app.security.masking import mask_mapping

log = get_logger(__name__)


def audit(action: str, *, outcome: str = "success", actor_type: str = "system", actor_id: str = "",
          resource_type: str = "", resource_id: str | int = "", details: dict[str, Any] | None = None) -> None:
    """Record a security-relevant event. Never raises."""
    try:
        with session_scope() as db:
            db.add(AuditLog(
                actor_type=actor_type, actor_id=str(actor_id)[:60], action=action, outcome=outcome,
                resource_type=resource_type, resource_id=str(resource_id)[:60],
                details_json=json.dumps(mask_mapping(details or {}), default=str)[:4000],
            ))
    except Exception as exc:  # pragma: no cover - audit must not break the request
        log.error("Audit write failed for %s: %s", action, type(exc).__name__)

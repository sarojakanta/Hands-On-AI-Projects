"""Audit logging.

``AuditService`` writes into the caller's session, so the audit row commits or rolls back
together with the business change it describes.

``record_independent`` writes in its own short transaction. Use it for security events that
must persist even when the request fails, e.g. authorisation denials.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from enum import StrEnum
from typing import Any

from sqlalchemy.orm import Session

from app.logging_config import get_logger, redact
from models.system import AuditLog

logger = get_logger(__name__)

_SENSITIVE_KEY = re.compile(r"(?i)(password|secret|token|authorization|api[_-]?key|credential)")
_MAX_VALUE_LENGTH = 500


class AuditAction(StrEnum):
    LOGIN_SUCCESS = "LOGIN_SUCCESS"
    LOGIN_FAILED = "LOGIN_FAILED"
    LOGIN_LOCKED = "LOGIN_LOCKED"
    LOGIN_RATE_LIMITED = "LOGIN_RATE_LIMITED"
    ACCOUNT_LOCKED = "ACCOUNT_LOCKED"
    LOGOUT = "LOGOUT"
    TOKEN_REFRESHED = "TOKEN_REFRESHED"
    TOKEN_REFRESH_FAILED = "TOKEN_REFRESH_FAILED"
    TOKEN_REUSE_DETECTED = "TOKEN_REUSE_DETECTED"
    TOKEN_REJECTED = "TOKEN_REJECTED"
    ACCESS_DENIED = "ACCESS_DENIED"
    PASSWORD_CHANGED = "PASSWORD_CHANGED"
    PASSWORD_RESET = "PASSWORD_RESET"
    USER_CREATED = "USER_CREATED"
    USER_UPDATED = "USER_UPDATED"
    USER_UNLOCKED = "USER_UNLOCKED"
    SESSIONS_REVOKED = "SESSIONS_REVOKED"
    POLICY_DECISION = "POLICY_DECISION"
    TOOL_EXECUTED = "TOOL_EXECUTED"
    TRANSACTION_INGESTED = "TRANSACTION_INGESTED"
    TRANSACTIONS_RESCORED = "TRANSACTIONS_RESCORED"
    ALERT_STATUS_CHANGED = "ALERT_STATUS_CHANGED"
    RISK_CONFIG_UPDATED = "RISK_CONFIG_UPDATED"
    MODEL_TRAINED = "MODEL_TRAINED"
    LLM_CONFIG_UPDATED = "LLM_CONFIG_UPDATED"
    LLM_PLAYGROUND_USED = "LLM_PLAYGROUND_USED"
    KNOWLEDGE_UPLOADED = "KNOWLEDGE_UPLOADED"
    KNOWLEDGE_APPROVED = "KNOWLEDGE_APPROVED"
    KNOWLEDGE_REJECTED = "KNOWLEDGE_REJECTED"
    KNOWLEDGE_UPDATED = "KNOWLEDGE_UPDATED"
    KNOWLEDGE_DELETED = "KNOWLEDGE_DELETED"
    KNOWLEDGE_SEARCHED = "KNOWLEDGE_SEARCHED"
    KNOWLEDGE_ASKED = "KNOWLEDGE_ASKED"
    INVESTIGATION_STARTED = "INVESTIGATION_STARTED"
    INVESTIGATION_COMPLETED = "INVESTIGATION_COMPLETED"
    INVESTIGATION_NOTE_ADDED = "INVESTIGATION_NOTE_ADDED"
    INVESTIGATION_ASSIGNED = "INVESTIGATION_ASSIGNED"
    INVESTIGATION_CLOSED = "INVESTIGATION_CLOSED"
    APPROVAL_REQUESTED = "APPROVAL_REQUESTED"
    APPROVAL_DECIDED = "APPROVAL_DECIDED"
    ACTION_EXECUTED = "ACTION_EXECUTED"
    ACTION_EXECUTION_FAILED = "ACTION_EXECUTION_FAILED"
    INVESTIGATION_RUN_INTERRUPTED = "INVESTIGATION_RUN_INTERRUPTED"
    DATABASE_BACKUP = "DATABASE_BACKUP"
    TRANSACTION_HELD = "TRANSACTION_HELD"
    CUSTOMER_CHALLENGE_SENT = "CUSTOMER_CHALLENGE_SENT"
    CUSTOMER_CONFIRMED_GENUINE = "CUSTOMER_CONFIRMED_GENUINE"
    CUSTOMER_REPORTED_FRAUD = "CUSTOMER_REPORTED_FRAUD"
    CHALLENGE_EXPIRED = "CHALLENGE_EXPIRED"
    HOLD_RELEASED = "HOLD_RELEASED"
    HOLD_KEPT = "HOLD_KEPT"


def sanitize_details(details: Mapping[str, Any] | None) -> dict[str, Any]:
    """Drop secret-looking keys and redact/truncate values before they are stored."""
    clean: dict[str, Any] = {}
    for key, value in (details or {}).items():
        if _SENSITIVE_KEY.search(key):
            clean[key] = "***REDACTED***"
        elif isinstance(value, Mapping):
            clean[key] = sanitize_details(value)
        elif isinstance(value, list | tuple | set | frozenset):
            clean[key] = [redact(str(v))[:_MAX_VALUE_LENGTH] for v in value]
        elif isinstance(value, bool | int | float) or value is None:
            clean[key] = value
        else:
            clean[key] = redact(str(value))[:_MAX_VALUE_LENGTH]
    return clean


def _build(
    action: AuditAction | str,
    *,
    actor_type: str,
    actor_id: str | None,
    outcome: str,
    entity_type: str | None,
    entity_id: str | None,
    ip_address: str | None,
    details: Mapping[str, Any] | None,
) -> AuditLog:
    return AuditLog(
        actor_type=actor_type,
        actor_id=actor_id,
        action=str(action),
        entity_type=entity_type,
        entity_id=entity_id,
        outcome=outcome,
        ip_address=ip_address,
        details=sanitize_details(details),
    )


class AuditService:
    def __init__(self, session: Session) -> None:
        self.session = session

    def record(
        self,
        action: AuditAction | str,
        *,
        actor_type: str = "USER",
        actor_id: str | None = None,
        outcome: str = "SUCCESS",
        entity_type: str | None = None,
        entity_id: str | None = None,
        ip_address: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> AuditLog:
        entry = _build(action, actor_type=actor_type, actor_id=actor_id, outcome=outcome,
                       entity_type=entity_type, entity_id=entity_id, ip_address=ip_address, details=details)
        self.session.add(entry)
        return entry


def record_independent(
    action: AuditAction | str,
    *,
    actor_type: str = "USER",
    actor_id: str | None = None,
    outcome: str = "SUCCESS",
    entity_type: str | None = None,
    entity_id: str | None = None,
    ip_address: str | None = None,
    details: Mapping[str, Any] | None = None,
) -> None:
    """Persist an audit event in its own transaction. Failures are logged, never swallowed silently."""
    from database.session import get_session_factory

    session = get_session_factory()()
    try:
        session.add(_build(action, actor_type=actor_type, actor_id=actor_id, outcome=outcome,
                           entity_type=entity_type, entity_id=entity_id, ip_address=ip_address, details=details))
        session.commit()
    except Exception:
        session.rollback()
        logger.exception("Failed to write audit event", extra={"audit_action": str(action)})
        raise
    finally:
        session.close()

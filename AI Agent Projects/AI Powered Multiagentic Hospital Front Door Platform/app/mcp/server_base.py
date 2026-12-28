"""Shared plumbing for MCP servers: token authentication, tool permissions, error envelopes.

Every tool takes an ``auth_token`` argument. It is a short-lived JWT minted by the backend
(never by an LLM) that names the calling agent, the verified patient (if any) and the exact
tool it may call. The server validates it and applies :mod:`app.guardrails.tool_permissions`
before running any business logic, so a compromised or confused agent cannot bypass authorization.

Tool result envelope: ``{"ok": true, "data": ...}`` or ``{"ok": false, "error": {"code", "message", "details"}}``.
"""
import contextvars
import functools
import time
from dataclasses import dataclass
from typing import Any, Callable

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import AppError, Forbidden, Unauthorized
from app.core.logging import configure_logging, get_logger
from app.database.session import session_scope
from app.guardrails.tool_permissions import check_tool_permission
from app.security.audit import audit
from app.security.authentication import decode_token
from app.security.authorization import Principal

log = get_logger("mcp.server")


@dataclass
class ToolContext:
    db: Session
    principal: Principal


_ctx: contextvars.ContextVar[ToolContext] = contextvars.ContextVar("mcp_tool_ctx")


def ctx() -> ToolContext:
    """The authenticated context of the tool call currently executing."""
    return _ctx.get()


def principal_from_token(token: str, tool: str) -> Principal:
    """Validate the capability token and bind it to ``tool``."""
    if not token:
        raise Unauthorized("Missing capability token", code="TOKEN_INVALID")
    claims = decode_token(token, "mcp")
    if claims.get("tool") != tool:
        raise Forbidden("Token was not issued for this tool", code="TOKEN_INVALID")
    return Principal(
        session_id=claims.get("sid", ""), agent=claims.get("agent", ""), role=claims.get("role", "anonymous"),
        patient_id=claims.get("pid"), staff_id=claims.get("stf"), staff_role=claims.get("srl"),
        approval_id=claims.get("apr"),
    )


def error_envelope(exc: AppError) -> dict[str, Any]:
    return {"ok": False, "error": {"code": exc.code, "message": exc.message, "details": exc.details,
                                   "status": exc.status_code}}


def mcp_tool(fn: Callable[..., Any]) -> Callable[..., dict[str, Any]]:
    """Wrap a tool with authentication, authorization, error handling and logging.

    The wrapped function keeps its original signature (so FastMCP derives the input schema from it)
    and reads the authenticated context through :func:`ctx`.
    """
    name = fn.__name__

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        started = time.perf_counter()
        token = kwargs.get("auth_token", "")
        agent = "?"
        try:
            principal = principal_from_token(token, name)
            agent = principal.agent
            check_tool_permission(name, principal)
            with session_scope() as db:
                reset = _ctx.set(ToolContext(db, principal))
                try:
                    data = fn(*args, **kwargs)
                finally:
                    _ctx.reset(reset)
            outcome = "ok"
            result: dict[str, Any] = {"ok": True, "data": data}
        except AppError as exc:
            outcome = exc.code
            result = error_envelope(exc)
        except Exception as exc:  # unexpected: never leak internals to the caller
            outcome = "INTERNAL_ERROR"
            log.exception("Tool %s crashed: %s", name, type(exc).__name__)
            audit("tool_error", outcome="failure", resource_type="mcp_tool", resource_id=name,
                  details={"error": type(exc).__name__})
            result = {"ok": False, "error": {"code": "INTERNAL_ERROR", "message": "The tool failed unexpectedly.",
                                             "details": {}}}
        # Log tool, agent and outcome only: arguments may contain PII.
        log.info("tool=%s agent=%s outcome=%s ms=%d", name, agent, outcome, (time.perf_counter() - started) * 1000)
        return result

    return wrapper


def bootstrap_server() -> None:
    """Common start-up for a server process: logging to stderr (stdout carries the MCP protocol)."""
    configure_logging(get_settings().log_level)

"""MCP client: spawns each MCP server as a stdio subprocess and invokes tools over the MCP protocol.

* Tools are discovered with ``tools/list``; routing from tool name to server uses that discovery.
* Every call carries a short-lived capability token minted here from a backend-built :class:`Principal`.
* The tool permission matrix is checked before the call (the server checks it again).
Each server connection runs in its own background task so that the underlying anyio scopes are
entered and exited by the same task regardless of who calls ``start``/``aclose``.
"""
import asyncio
import importlib.util
import json
import os
import sys
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from datetime import timedelta
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from app.core.config import BASE_DIR, DATA_DIR, get_settings
from app.core.errors import AppError
from app.core.logging import get_logger
from app.guardrails.tool_permissions import check_tool_permission
from app.security.authentication import create_token
from app.security.authorization import Principal

log = get_logger(__name__)

SERVER_MODULES = {
    "hospital": "app.mcp.servers.hospital_server",
    "patient": "app.mcp.servers.patient_server",
    "appointment": "app.mcp.servers.appointment_server",
    "insurance": "app.mcp.servers.insurance_server",
    "notification": "app.mcp.servers.notification_server",
    "escalation": "app.mcp.servers.escalation_server",
}
TOKEN_TTL = timedelta(seconds=60)
CALL_TIMEOUT = 90.0
START_TIMEOUT = 180.0


@dataclass
class ToolInfo:
    name: str
    server: str
    description: str
    input_schema: dict
    output_schema: dict | None = None


@dataclass
class ToolResult:
    ok: bool
    data: dict = field(default_factory=dict)
    error: dict = field(default_factory=dict)

    @property
    def code(self) -> str:
        return self.error.get("code", "")

    def unwrap(self) -> dict:
        """Return data or raise :class:`AppError` carrying the structured error."""
        if self.ok:
            return self.data
        err = AppError(self.error.get("message", "Tool failed"), code=self.error.get("code", "TOOL_ERROR"),
                       details=self.error.get("details"))
        status = self.error.get("status")
        if not isinstance(status, int):
            status = {"TOOL_FORBIDDEN": 403, "STAFF_FORBIDDEN": 403, "FORBIDDEN": 403, "MCP_UNAVAILABLE": 503,
                      "TOOL_NOT_FOUND": 404, "VALIDATION_FAILED": 422}.get(err.code, 400)
        err.status_code = status
        raise err


def mint_token(principal: Principal, tool: str) -> str:
    """Create a capability token bound to one tool and one principal."""
    extra = {"sid": principal.session_id, "agent": principal.agent, "role": principal.role, "tool": tool}
    for key, value in (("pid", principal.patient_id), ("stf", principal.staff_id), ("srl", principal.staff_role),
                       ("apr", principal.approval_id)):
        if value is not None:
            extra[key] = value
    return create_token("mcp", principal.session_id or principal.agent or "anon", TOKEN_TTL, extra)


class _ServerConnection:
    """One MCP server subprocess plus its client session, owned by a single background task."""

    def __init__(self, name: str, module: str):
        self.name, self.module = name, module
        self.session: ClientSession | None = None
        self.tools: list[ToolInfo] = []
        self._ready = asyncio.Event()
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None
        self.error: Exception | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name=f"mcp-{self.name}")
        await asyncio.wait_for(self._ready.wait(), START_TIMEOUT)
        if self.error:
            raise RuntimeError(f"MCP server '{self.name}' failed to start: {type(self.error).__name__}") from self.error

    async def _run(self) -> None:
        env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
        env["SECRET_KEY"] = get_settings().secret  # same signing key for token validation
        params = StdioServerParameters(command=sys.executable, args=["-m", self.module], env=env, cwd=str(BASE_DIR))
        try:
            async with AsyncExitStack() as stack:
                # Server stderr goes to a real file: it needs a file descriptor (pytest's capture has none)
                # and keeps server logs out of the API console.
                log_dir = Path(os.getenv("MCP_LOG_DIR", str(DATA_DIR / "logs")))
                log_dir.mkdir(parents=True, exist_ok=True)
                errlog = stack.enter_context(open(log_dir / f"mcp-{self.name}.log", "a", encoding="utf-8"))
                read, write = await stack.enter_async_context(stdio_client(params, errlog=errlog))
                session = await stack.enter_async_context(ClientSession(read, write))
                await session.initialize()
                listed = await session.list_tools()
                self.tools = [ToolInfo(t.name, self.name, t.description or "", t.inputSchema,
                                       getattr(t, "outputSchema", None)) for t in listed.tools]
                self.session = session
                log.info("MCP server '%s' ready with %d tools", self.name, len(self.tools))
                self._ready.set()
                await self._stop.wait()
        except Exception as exc:  # noqa: BLE001
            self.error = exc
            log.error("MCP server '%s' stopped: %s", self.name, type(exc).__name__)
        finally:
            self.session = None
            self._ready.set()

    async def close(self) -> None:
        self._stop.set()
        if self._task:
            try:
                await asyncio.wait_for(self._task, 15)
            except Exception:  # noqa: BLE001
                self._task.cancel()


class MCPClient:
    """Facade used by agents (through :class:`ToolGateway`) and tests."""

    def __init__(self, servers: list[str] | None = None):
        available = [n for n, m in SERVER_MODULES.items() if importlib.util.find_spec(m) is not None]
        self.server_names = [s for s in (servers or available) if s in SERVER_MODULES]
        self._conns: dict[str, _ServerConnection] = {}
        self.tools: dict[str, ToolInfo] = {}
        self.started = False

    async def start(self) -> None:
        get_settings()  # ensure SECRET_KEY exists in the environment before spawning
        conns = {n: _ServerConnection(n, SERVER_MODULES[n]) for n in self.server_names}
        results = await asyncio.gather(*(c.start() for c in conns.values()), return_exceptions=True)
        failures = [r for r in results if isinstance(r, Exception)]
        self._conns = {n: c for n, c in conns.items() if c.session is not None}
        for conn in self._conns.values():
            for tool in conn.tools:
                self.tools[tool.name] = tool
        self.started = True
        for f in failures:
            log.error("MCP start failure: %s", f)
        if failures and not self._conns:
            raise RuntimeError("No MCP server could be started")

    async def aclose(self) -> None:
        await asyncio.gather(*(c.close() for c in self._conns.values()), return_exceptions=True)
        self._conns.clear()
        self.tools.clear()
        self.started = False

    def list_tools(self, server: str | None = None) -> list[ToolInfo]:
        return [t for t in self.tools.values() if server is None or t.server == server]

    async def call_tool(self, tool: str, arguments: dict[str, Any], principal: Principal,
                        timeout: float | None = None) -> ToolResult:
        """Invoke ``tool`` as ``principal``. Never raises for expected failures; returns a structured error."""
        info = self.tools.get(tool)
        if info is None:
            return ToolResult(False, error={"code": "TOOL_NOT_FOUND", "message": f"Unknown tool '{tool}'", "details": {}})
        try:
            check_tool_permission(tool, principal)
        except AppError as exc:
            return ToolResult(False, error={"code": exc.code, "message": exc.message, "details": exc.details})
        conn = self._conns.get(info.server)
        if conn is None or conn.session is None:
            return ToolResult(False, error={"code": "MCP_UNAVAILABLE", "message": "Service temporarily unavailable",
                                            "details": {}})
        args = {**arguments, "auth_token": mint_token(principal, tool)}
        try:
            res = await asyncio.wait_for(conn.session.call_tool(tool, args, read_timeout_seconds=timedelta(
                seconds=timeout or CALL_TIMEOUT)), timeout or CALL_TIMEOUT)
        except Exception as exc:  # noqa: BLE001
            log.error("MCP call %s failed: %s", tool, type(exc).__name__)
            return ToolResult(False, error={"code": "MCP_UNAVAILABLE", "message": "Service temporarily unavailable",
                                            "details": {}})
        return self._parse(res)

    @staticmethod
    def _parse(res) -> ToolResult:
        payload = getattr(res, "structuredContent", None)
        if payload is None:
            text = "".join(getattr(c, "text", "") for c in res.content)
            try:
                payload = json.loads(text)
            except ValueError:
                payload = None
        if res.isError or not isinstance(payload, dict) or "ok" not in payload:
            message = "".join(getattr(c, "text", "") for c in res.content)[:200] or "Tool call failed"
            code = "VALIDATION_FAILED" if "validation error" in message.lower() else "TOOL_ERROR"
            return ToolResult(False, error={"code": code, "message": message, "details": {}})
        if payload["ok"]:
            return ToolResult(True, data=payload.get("data") or {})
        return ToolResult(False, error=payload.get("error") or {})

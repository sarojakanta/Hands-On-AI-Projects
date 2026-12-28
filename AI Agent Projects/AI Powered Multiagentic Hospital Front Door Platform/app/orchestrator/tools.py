"""Per-turn tool gateway between agents and the MCP client.

Agents get an :class:`AgentTools` bound to their own name. The principal for each call is built
here from the server-side session (fresh on every call, so a verification that just happened is
visible) or, when resuming an approved workflow, from the approval record. Neither the user nor
the LLM can supply identity.
"""
from dataclasses import dataclass
from typing import Any

from app.core.logging import get_logger
from app.database.session import session_scope
from app.mcp.client import MCPClient, ToolResult
from app.security.authorization import Principal
from app.services.session_service import SessionService

log = get_logger(__name__)


@dataclass
class SystemGrant:
    """Authority for a resumed workflow: exactly one decided approval for one patient."""

    approval_id: int
    patient_id: int | None


class ToolGateway:
    def __init__(self, mcp: MCPClient, session_id: str, conversation_id: str, grant: SystemGrant | None = None):
        self.mcp = mcp
        self.session_id = session_id
        self.conversation_id = conversation_id
        self.grant = grant
        self.calls: list[dict] = []

    def principal(self, agent: str) -> Principal:
        if self.grant is not None:
            return Principal(session_id=self.session_id, agent=agent, role="system",
                             patient_id=self.grant.patient_id, approval_id=self.grant.approval_id)
        with session_scope() as db:
            return SessionService(db).principal(self.session_id, agent)

    def verification(self) -> dict:
        if self.grant is not None:
            return {"verified": self.grant.patient_id is not None, "system": True}
        with session_scope() as db:
            return SessionService(db).verification_summary(self.session_id)

    async def call(self, agent: str, tool: str, **arguments: Any) -> ToolResult:
        args = {k: v for k, v in arguments.items() if v is not None}
        result = await self.mcp.call_tool(tool, args, self.principal(agent))
        self.calls.append({"agent": agent, "tool": tool, "ok": result.ok, "code": result.code or None})
        return result

    def for_agent(self, agent: str) -> "AgentTools":
        return AgentTools(self, agent)


class AgentTools:
    """The only way an agent can reach backend capabilities."""

    def __init__(self, gateway: ToolGateway, agent: str):
        self._gw = gateway
        self.agent = agent

    async def call(self, tool: str, **arguments: Any) -> ToolResult:
        return await self._gw.call(self.agent, tool, **arguments)

    def verification(self) -> dict:
        return self._gw.verification()

    @property
    def catalog(self) -> dict:
        """Tools the MCP servers expose (name -> ToolInfo); agentic mode builds its tool list from it."""
        return dict(getattr(self._gw.mcp, "tools", {}) or {})

    @property
    def conversation_id(self) -> str:
        return self._gw.conversation_id

    @property
    def resuming(self) -> SystemGrant | None:
        return self._gw.grant

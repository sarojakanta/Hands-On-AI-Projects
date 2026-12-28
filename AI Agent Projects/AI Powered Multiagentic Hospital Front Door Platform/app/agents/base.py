"""Agent base class and shared helpers.

Agents are stateless: they read the LangGraph state, call allow-listed MCP tools through
:class:`AgentTools`, and return a partial state update. They never touch the database.
"""
from datetime import datetime
from typing import Any

from app.integrations.llm.manager import LLMManager
from app.mcp.client import ToolResult
from app.orchestrator.state import ConversationState
from app.orchestrator.tools import AgentTools

# Notification statuses meaning "accepted and being sent by the background worker".
ON_ITS_WAY = ("queued", "sending", "retrying")

TOOL_FAILURE = ("I'm having trouble reaching that hospital service right now. Please try again in a moment, "
                "or ask for a staff member.")


class Agent:
    name = "base"
    #: True when the agent implements :meth:`run_agentic` (LLM-chosen tools, see ``app.agents.runtime``).
    supports_agentic = False

    def __init__(self, llm: LLMManager | None = None):
        self.llm = llm

    async def run(self, state: ConversationState, tools: AgentTools) -> dict[str, Any]:
        raise NotImplementedError

    async def run_agentic(self, state: ConversationState, tools: AgentTools) -> dict[str, Any] | None:
        """Agentic turn. Returning ``None`` hands the turn to the deterministic :meth:`run`."""
        return None


def reply(text: str, status: str = "completed", *, ui: dict | None = None, workflow: dict | None = None,
          next_agent: str | None = None, **extra: Any) -> dict[str, Any]:
    """Build a partial state update. ``next_agent`` is always set so routing never loops by accident."""
    update: dict[str, Any] = {"response": text, "status": status, "next_agent": next_agent}
    if ui is not None:
        update["ui"] = ui
    if workflow is not None:
        update["workflow"] = workflow
    update.update(extra)
    return update


def when(iso: str | datetime) -> str:
    ts = datetime.fromisoformat(iso) if isinstance(iso, str) else iso
    return ts.strftime("%a %d %b, %I:%M %p").replace(" 0", " ")


def failure_text(result: ToolResult, default: str = TOOL_FAILURE) -> str:
    """User-safe text for a structured tool error."""
    friendly = {
        "VALIDATION_FAILED": "Some of those details don't look right. Please check and try again.",
        "MCP_UNAVAILABLE": TOOL_FAILURE,
        "INTERNAL_ERROR": TOOL_FAILURE,
        "TOOL_FORBIDDEN": "I'm not able to do that here.",
        "FORBIDDEN": "I couldn't find that among your records.",
        "RATE_LIMITED": result.error.get("message", "Please wait a moment and try again."),
    }
    if result.code in friendly:
        return friendly[result.code]
    text = (result.error.get("message") or default).strip()
    # Agents often append another sentence, so always end with punctuation.
    return text if text.endswith((".", "!", "?")) else text + "."

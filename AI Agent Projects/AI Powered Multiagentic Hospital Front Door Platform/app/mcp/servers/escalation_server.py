"""Escalation MCP server: support tickets, approval requests and staff review decisions."""
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from app.core.errors import Forbidden
from app.mcp.server_base import bootstrap_server, ctx, mcp_tool
from app.services.approval_service import ApprovalService, approval_out
from app.services.ticket_service import TicketService

mcp = FastMCP("escalation")

Category = Annotated[str, Field(pattern="^(handoff|complaint|emergency|appointment|insurance|records|general)$")]
Priority = Annotated[str, Field(pattern="^(low|normal|high|critical)$")]


@mcp.tool()
@mcp_tool
def create_support_ticket(auth_token: str, category: Category, priority: Priority,
                          subject: Annotated[str, Field(min_length=3, max_length=200)],
                          description: Annotated[str, Field(max_length=4000)] = "",
                          conversation_id: Annotated[str | None, Field(max_length=40)] = None) -> dict[str, Any]:
    """Open a support ticket in the staff handoff queue. Contact identifiers are masked before storage."""
    c = ctx()
    return {"ticket": TicketService(c.db).create(c.principal, category, priority, subject, description, conversation_id)}


@mcp.tool()
@mcp_tool
def get_ticket_status(auth_token: str, reference: Annotated[str, Field(min_length=5, max_length=20)]) -> dict[str, Any]:
    """Status of a ticket raised from this session (or by the verified patient)."""
    c = ctx()
    return {"ticket": TicketService(c.db).status_for_requester(c.principal, reference)}


@mcp.tool()
@mcp_tool
def create_approval_request(auth_token: str,
                            type: Annotated[str, Field(pattern="^(late_cancellation|late_reschedule|insurance_exception|answer_review|appointment_conflict)$")],
                            summary: Annotated[str, Field(min_length=3, max_length=300)],
                            payload: dict[str, Any],
                            priority: Priority = "normal",
                            conversation_id: Annotated[str | None, Field(max_length=40)] = None) -> dict[str, Any]:
    """Pause a workflow and ask authorized hospital staff for a decision."""
    c = ctx()
    approval = ApprovalService(c.db).create_from_agent(c.principal, type, summary, payload, priority, conversation_id)
    return {"approval": approval_out(approval)}


@mcp.tool()
@mcp_tool
def assign_human_agent(auth_token: str, ticket_id: Annotated[int, Field(ge=1)],
                       assignee_staff_id: Annotated[int | None, Field(ge=1)] = None) -> dict[str, Any]:
    """Assign a support ticket to a staff member (defaults to the caller). Staff only."""
    c = ctx()
    p = c.principal
    return {"ticket": TicketService(c.db).assign(p.staff_id, p.staff_role, ticket_id, assignee_staff_id)}


@mcp.tool()
@mcp_tool
def submit_human_review(auth_token: str, approval_id: Annotated[int, Field(ge=1)],
                        decision: Annotated[str, Field(pattern="^(approve|reject|modify|escalate)$")],
                        reason: Annotated[str, Field(min_length=3, max_length=1000)],
                        modified_payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Record an authorized staff decision on a pending approval. The backend then resumes the workflow."""
    c = ctx()
    p = c.principal
    if p.staff_id is None:
        raise Forbidden("Staff identity required", code="STAFF_FORBIDDEN")
    approval = ApprovalService(c.db).decide(approval_id, p.staff_id, p.staff_role, decision, reason, modified_payload)
    return {"approval": approval_out(approval)}


def main() -> None:
    bootstrap_server()
    mcp.run("stdio")


if __name__ == "__main__":
    main()

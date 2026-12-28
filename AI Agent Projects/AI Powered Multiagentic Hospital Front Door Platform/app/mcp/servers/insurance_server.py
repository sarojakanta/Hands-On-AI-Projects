"""Insurance MCP server: mock eligibility checks, document requirements, staff verification requests."""
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from app.mcp.server_base import bootstrap_server, ctx, mcp_tool
from app.services.insurance_service import InsuranceService

mcp = FastMCP("insurance")


@mcp.tool()
@mcp_tool
def check_insurance_eligibility(auth_token: str, provider: Annotated[str, Field(min_length=2, max_length=80)],
                                member_id: Annotated[str, Field(min_length=6, max_length=24)]) -> dict[str, Any]:
    """Check policy eligibility with the (mock) insurer for the verified patient. Not a claim approval."""
    c = ctx()
    return InsuranceService(c.db).check_eligibility(c.principal, provider, member_id)


@mcp.tool()
@mcp_tool
def get_required_documents(auth_token: str, provider: Annotated[str | None, Field(max_length=80)] = None) -> dict[str, Any]:
    """Partner insurers, or the documents a given insurer requires."""
    return InsuranceService(ctx().db).required_documents(provider)


@mcp.tool()
@mcp_tool
def submit_insurance_verification(auth_token: str, reference: Annotated[str, Field(min_length=5, max_length=20)],
                                  note: Annotated[str, Field(max_length=300)] = "",
                                  conversation_id: Annotated[str | None, Field(max_length=40)] = None) -> dict[str, Any]:
    """Send an eligibility result to the hospital insurance desk for manual verification."""
    c = ctx()
    return InsuranceService(c.db).submit_verification(c.principal, reference, note, conversation_id)


def main() -> None:
    bootstrap_server()
    mcp.run("stdio")


if __name__ == "__main__":
    main()

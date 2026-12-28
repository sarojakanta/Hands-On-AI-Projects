"""Patient MCP server: intake and simulated OTP verification.

The session acted on always comes from the signed capability token (``principal.session_id``),
so one session cannot verify or read another session's identity.
"""
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from app.mcp.server_base import bootstrap_server, ctx, mcp_tool
from app.services.patient_service import PatientService

mcp = FastMCP("patient")


@mcp.tool()
@mcp_tool
def create_patient_intake(auth_token: str,
                          full_name: Annotated[str, Field(min_length=2, max_length=80)],
                          phone: Annotated[str, Field(min_length=8, max_length=20)],
                          consent: bool,
                          email: Annotated[str | None, Field(max_length=160)] = None) -> dict[str, Any]:
    """Record minimum patient contact details for this session (requires consent)."""
    c = ctx()
    return PatientService(c.db).create_intake(c.principal.session_id, full_name, phone, email, consent)


@mcp.tool()
@mcp_tool
def request_phone_otp(auth_token: str, channel: Annotated[str, Field(pattern="^sms$")] = "sms") -> dict[str, Any]:
    """Send a one-time code to the mobile number captured at intake (simulated SMS)."""
    c = ctx()
    return PatientService(c.db).request_otp(c.principal.session_id, channel)


@mcp.tool()
@mcp_tool
def verify_phone_otp(auth_token: str, code: Annotated[str, Field(min_length=6, max_length=6, pattern=r"^\d{6}$")]) -> dict[str, Any]:
    """Verify the one-time code. On success the session becomes a verified patient session."""
    c = ctx()
    return PatientService(c.db).verify_otp(c.principal.session_id, code)


@mcp.tool()
@mcp_tool
def get_verified_patient_profile(auth_token: str) -> dict[str, Any]:
    """Minimal, masked profile of the verified patient."""
    c = ctx()
    return PatientService(c.db).profile(c.principal)


@mcp.tool()
@mcp_tool
def update_patient_contact(auth_token: str, email: Annotated[str | None, Field(max_length=160)] = None) -> dict[str, Any]:
    """Update the verified patient's e-mail address."""
    c = ctx()
    return PatientService(c.db).update_contact(c.principal, email)


def main() -> None:
    bootstrap_server()
    mcp.run("stdio")


if __name__ == "__main__":
    main()

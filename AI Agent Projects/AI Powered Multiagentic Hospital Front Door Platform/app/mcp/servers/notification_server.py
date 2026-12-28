"""Notification MCP server: appointment confirmations, reminders and general patient messages (mock SMS/e-mail)."""
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from app.mcp.server_base import bootstrap_server, ctx, mcp_tool
from app.services.notification_service import NotificationService

mcp = FastMCP("notification")


@mcp.tool()
@mcp_tool
def send_appointment_confirmation(auth_token: str, appointment_id: Annotated[int, Field(ge=1)]) -> dict[str, Any]:
    """Send the booking confirmation for the patient's confirmed appointment (idempotent)."""
    c = ctx()
    return {"notifications": NotificationService(c.db).send_appointment_confirmation(c.principal, appointment_id)}


@mcp.tool()
@mcp_tool
def send_appointment_reminder(auth_token: str, appointment_id: Annotated[int, Field(ge=1)]) -> dict[str, Any]:
    """Send a reminder for an upcoming confirmed appointment (idempotent)."""
    c = ctx()
    return {"notifications": NotificationService(c.db).send_appointment_reminder(c.principal, appointment_id)}


@mcp.tool()
@mcp_tool
def send_patient_notification(auth_token: str, subject: Annotated[str, Field(min_length=1, max_length=120)],
                              message: Annotated[str, Field(min_length=1, max_length=600)]) -> dict[str, Any]:
    """Send a general message to the verified patient."""
    c = ctx()
    return {"notifications": NotificationService(c.db).send_patient_notification(c.principal, subject, message)}


def main() -> None:
    bootstrap_server()
    mcp.run("stdio")


if __name__ == "__main__":
    main()

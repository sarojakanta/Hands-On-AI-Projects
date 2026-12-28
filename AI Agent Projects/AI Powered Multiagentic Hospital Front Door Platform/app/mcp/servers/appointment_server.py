"""Appointment MCP server: doctor search, availability and booking operations.

Ownership of appointments is enforced inside :class:`AppointmentService` using the patient id
carried by the backend-signed capability token. Patient ids are never accepted as tool arguments.
"""
from datetime import datetime
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from app.mcp.server_base import bootstrap_server, ctx, mcp_tool
from app.services.appointment_service import AppointmentService
from app.services.doctor_service import DoctorService

mcp = FastMCP("appointment")


@mcp.tool()
@mcp_tool
def search_doctors(auth_token: str, query: Annotated[str, Field(max_length=200)] = "",
                   limit: Annotated[int, Field(ge=1, le=20)] = 8) -> dict[str, Any]:
    """Search doctors by specialty words, department, specialization or doctor name."""
    doctors = DoctorService(ctx().db).search(query, limit)
    return {"doctors": [d.model_dump(mode="json") for d in doctors]}


@mcp.tool()
@mcp_tool
def get_doctor_details(auth_token: str, doctor_id: Annotated[int, Field(ge=1)]) -> dict[str, Any]:
    """Details for one doctor."""
    return {"doctor": DoctorService(ctx().db).get(doctor_id).model_dump(mode="json")}


@mcp.tool()
@mcp_tool
def get_available_slots(auth_token: str, doctor_id: Annotated[int, Field(ge=1)],
                        date_from: Annotated[str | None, Field(description="ISO datetime")] = None,
                        date_to: Annotated[str | None, Field(description="ISO datetime")] = None,
                        limit: Annotated[int, Field(ge=1, le=50)] = 10) -> dict[str, Any]:
    """Open future slots for a doctor."""
    start = datetime.fromisoformat(date_from) if date_from else None
    end = datetime.fromisoformat(date_to) if date_to else None
    slots = DoctorService(ctx().db).available_slots(doctor_id, start, end, limit)
    return {"slots": [s.model_dump(mode="json") for s in slots]}


@mcp.tool()
@mcp_tool
def create_appointment_request(auth_token: str, slot_id: Annotated[int, Field(ge=1)],
                               visit_type: Annotated[str, Field(pattern="^(consultation|follow_up)$")] = "consultation") -> dict[str, Any]:
    """Hold a slot for the verified patient. The hold expires if the booking is not confirmed."""
    c = ctx()
    return {"appointment": AppointmentService(c.db).create_request(c.principal, slot_id, visit_type).model_dump(mode="json")}


@mcp.tool()
@mcp_tool
def confirm_appointment(auth_token: str, appointment_id: Annotated[int, Field(ge=1)]) -> dict[str, Any]:
    """Confirm a held appointment after the patient has explicitly agreed to the booking."""
    c = ctx()
    return {"appointment": AppointmentService(c.db).confirm(c.principal, appointment_id).model_dump(mode="json")}


@mcp.tool()
@mcp_tool
def get_patient_appointments(auth_token: str, upcoming_only: bool = True) -> dict[str, Any]:
    """The verified patient's own appointments."""
    c = ctx()
    items = AppointmentService(c.db).list_for_patient(c.principal, upcoming_only)
    return {"appointments": [a.model_dump(mode="json") for a in items]}


@mcp.tool()
@mcp_tool
def cancel_appointment(auth_token: str, appointment_id: Annotated[int, Field(ge=1)],
                       reason: Annotated[str, Field(max_length=200)] = "",
                       approval_id: Annotated[int | None, Field(ge=1)] = None) -> dict[str, Any]:
    """Cancel the patient's appointment. Inside the late-change window a staff approval is required."""
    c = ctx()
    return {"appointment": AppointmentService(c.db).cancel(c.principal, appointment_id, reason, approval_id).model_dump(mode="json")}


@mcp.tool()
@mcp_tool
def reschedule_appointment(auth_token: str, appointment_id: Annotated[int, Field(ge=1)],
                           new_slot_id: Annotated[int, Field(ge=1)],
                           approval_id: Annotated[int | None, Field(ge=1)] = None) -> dict[str, Any]:
    """Move the patient's appointment to another slot of the same doctor."""
    c = ctx()
    appt = AppointmentService(c.db).reschedule(c.principal, appointment_id, new_slot_id, approval_id)
    return {"appointment": appt.model_dump(mode="json")}


def main() -> None:
    bootstrap_server()
    mcp.run("stdio")


if __name__ == "__main__":
    main()

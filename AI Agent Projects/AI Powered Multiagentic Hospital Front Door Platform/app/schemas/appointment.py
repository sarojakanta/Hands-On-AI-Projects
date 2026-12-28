"""Appointment schemas."""
from datetime import datetime

from pydantic import BaseModel, Field


class AppointmentOut(BaseModel):
    id: int
    reference: str
    status: str
    doctor_id: int
    doctor_name: str
    department: str
    specialization: str
    room: str
    slot_id: int
    start_time: datetime
    end_time: datetime
    hold_expires_at: datetime | None = None
    free_change_allowed: bool = True  # False inside the late-change window (staff approval needed)


class AppointmentCreate(BaseModel):
    slot_id: int = Field(ge=1)
    visit_type: str = Field("consultation", pattern="^(consultation|follow_up)$")


class CancelRequest(BaseModel):
    reason: str = Field("", max_length=200)
    approval_id: int | None = None


class RescheduleRequest(BaseModel):
    new_slot_id: int = Field(ge=1)
    approval_id: int | None = None


class StaffAppointmentOut(BaseModel):
    """Front-desk view: patient name and a masked mobile number only (no clinical data)."""

    id: int
    reference: str
    status: str
    start_time: datetime
    end_time: datetime
    doctor_id: int
    doctor_name: str
    department: str
    room: str
    visit_type: str
    patient_name: str
    patient_phone_masked: str
    confirmed_at: datetime | None = None
    created_at: datetime

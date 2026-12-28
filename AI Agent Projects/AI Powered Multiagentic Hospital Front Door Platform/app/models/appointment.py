"""Appointments with a DB-level guard against double booking."""
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.clock import now
from app.database.base import Base
from app.models.hospital import AppointmentSlot, Doctor
from app.models.patient import Patient

ACTIVE_STATUSES = ("held", "confirmed")


class Appointment(Base):
    __tablename__ = "appointments"
    __table_args__ = (
        CheckConstraint(
            "status IN ('held','confirmed','cancelled','completed','no_show','rescheduled','expired')",
            name="appt_status",
        ),
        # A slot can have at most one active (held/confirmed) appointment.
        Index(
            "uq_active_appointment_slot",
            "slot_id",
            unique=True,
            sqlite_where=text("status IN ('held','confirmed')"),
            postgresql_where=text("status IN ('held','confirmed')"),
        ),
        Index("ix_appt_patient_status", "patient_id", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    reference: Mapped[str] = mapped_column(String(20), unique=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"))
    doctor_id: Mapped[int] = mapped_column(ForeignKey("doctors.id"), index=True)
    slot_id: Mapped[int] = mapped_column(ForeignKey("appointment_slots.id"))
    status: Mapped[str] = mapped_column(String(15), default="held")
    visit_type: Mapped[str] = mapped_column(String(30), default="consultation")
    hold_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    cancel_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    rescheduled_from_id: Mapped[int | None] = mapped_column(ForeignKey("appointments.id"), nullable=True)
    created_session_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)

    doctor: Mapped[Doctor] = relationship()
    slot: Mapped[AppointmentSlot] = relationship()
    patient: Mapped[Patient] = relationship()  # loaded only for the staff appointments view

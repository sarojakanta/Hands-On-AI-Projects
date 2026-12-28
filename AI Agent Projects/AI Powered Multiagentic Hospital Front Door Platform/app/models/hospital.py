"""Departments, specializations, doctors and appointment slots."""
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.clock import now
from app.database.base import Base


class Department(Base):
    __tablename__ = "departments"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    description: Mapped[str] = mapped_column(Text, default="")
    location: Mapped[str] = mapped_column(String(120), default="")
    phone_extension: Mapped[str] = mapped_column(String(20), default="")
    accepts_appointments: Mapped[bool] = mapped_column(Boolean, default=True)

    specializations: Mapped[list["Specialization"]] = relationship(back_populates="department")
    doctors: Mapped[list["Doctor"]] = relationship(back_populates="department")


class Specialization(Base):
    __tablename__ = "doctor_specializations"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True)
    department_id: Mapped[int] = mapped_column(ForeignKey("departments.id"), index=True)

    department: Mapped[Department] = relationship(back_populates="specializations")


class Doctor(Base):
    __tablename__ = "doctors"

    id: Mapped[int] = mapped_column(primary_key=True)
    full_name: Mapped[str] = mapped_column(String(120), index=True)
    department_id: Mapped[int] = mapped_column(ForeignKey("departments.id"), index=True)
    specialization_id: Mapped[int] = mapped_column(ForeignKey("doctor_specializations.id"), index=True)
    qualifications: Mapped[str] = mapped_column(String(200), default="")
    years_experience: Mapped[int] = mapped_column(Integer, default=0)
    languages: Mapped[str] = mapped_column(String(120), default="English")
    consultation_fee: Mapped[int] = mapped_column(Integer, default=0)
    room: Mapped[str] = mapped_column(String(40), default="")
    bio: Mapped[str] = mapped_column(Text, default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    department: Mapped[Department] = relationship(back_populates="doctors")
    specialization: Mapped[Specialization] = relationship()
    slots: Mapped[list["AppointmentSlot"]] = relationship(back_populates="doctor")


class AppointmentSlot(Base):
    """A bookable time window. ``status`` transitions are performed atomically."""

    __tablename__ = "appointment_slots"
    __table_args__ = (
        UniqueConstraint("doctor_id", "start_time", name="uq_slot_doctor_start"),
        CheckConstraint("end_time > start_time", name="slot_time_order"),
        CheckConstraint("status IN ('open','held','booked','blocked')", name="slot_status"),
        Index("ix_slot_lookup", "doctor_id", "status", "start_time"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    doctor_id: Mapped[int] = mapped_column(ForeignKey("doctors.id"))
    start_time: Mapped[datetime] = mapped_column(DateTime, index=True)
    end_time: Mapped[datetime] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(10), default="open")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)

    doctor: Mapped[Doctor] = relationship(back_populates="slots")

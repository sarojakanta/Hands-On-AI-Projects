"""Data access for appointments and slots."""
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session, joinedload

from app.core.clock import now
from app.models import Appointment, AppointmentSlot, Doctor
from app.models.appointment import ACTIVE_STATUSES


class AppointmentRepository:
    def __init__(self, db: Session):
        self.db = db

    def _base(self):
        return select(Appointment).options(
            joinedload(Appointment.doctor).joinedload(Doctor.department),
            joinedload(Appointment.doctor).joinedload(Doctor.specialization),
            joinedload(Appointment.slot),
        )

    def get(self, appointment_id: int) -> Appointment | None:
        return self.db.scalar(self._base().where(Appointment.id == appointment_id))

    def list_for_patient(self, patient_id: int, upcoming_only: bool = True) -> list[Appointment]:
        stmt = self._base().join(AppointmentSlot, Appointment.slot_id == AppointmentSlot.id).where(
            Appointment.patient_id == patient_id, Appointment.status.in_(ACTIVE_STATUSES))
        if upcoming_only:
            stmt = stmt.where(AppointmentSlot.start_time > now())
        return list(self.db.scalars(stmt.order_by(AppointmentSlot.start_time)).unique())

    def active_same_day(self, patient_id: int, doctor_id: int, day_start: datetime, day_end: datetime,
                        exclude_id: int | None = None) -> Appointment | None:
        stmt = select(Appointment).join(AppointmentSlot, Appointment.slot_id == AppointmentSlot.id).where(
            Appointment.patient_id == patient_id, Appointment.doctor_id == doctor_id,
            Appointment.status.in_(ACTIVE_STATUSES),
            AppointmentSlot.start_time >= day_start, AppointmentSlot.start_time < day_end)
        if exclude_id:
            stmt = stmt.where(Appointment.id != exclude_id)
        return self.db.scalar(stmt.limit(1))

    def overlapping(self, patient_id: int, start: datetime, end: datetime, exclude_id: int | None = None) -> Appointment | None:
        stmt = select(Appointment).join(AppointmentSlot, Appointment.slot_id == AppointmentSlot.id).where(
            Appointment.patient_id == patient_id, Appointment.status.in_(ACTIVE_STATUSES),
            AppointmentSlot.start_time < end, AppointmentSlot.end_time > start)
        if exclude_id:
            stmt = stmt.where(Appointment.id != exclude_id)
        return self.db.scalar(stmt.limit(1))

    def get_slot(self, slot_id: int) -> AppointmentSlot | None:
        return self.db.scalar(
            select(AppointmentSlot).options(joinedload(AppointmentSlot.doctor)).where(AppointmentSlot.id == slot_id))

    def transition_slot(self, slot_id: int, from_status: str, to_status: str) -> bool:
        """Atomic compare-and-set on slot status. Returns True if this call won the transition."""
        res = self.db.execute(
            update(AppointmentSlot).where(AppointmentSlot.id == slot_id, AppointmentSlot.status == from_status)
            .values(status=to_status))
        return res.rowcount == 1

    def list_for_staff(self, start: datetime, end: datetime, doctor_id: int | None, department_id: int | None,
                       statuses: list[str] | None, limit: int) -> list[Appointment]:
        """Appointments whose slot starts in [start, end), for the staff front-desk view."""
        stmt = (self._base().options(joinedload(Appointment.patient))
                .join(AppointmentSlot, Appointment.slot_id == AppointmentSlot.id)
                .join(Doctor, Appointment.doctor_id == Doctor.id)
                .where(AppointmentSlot.start_time >= start, AppointmentSlot.start_time < end))
        if doctor_id:
            stmt = stmt.where(Appointment.doctor_id == doctor_id)
        if department_id:
            stmt = stmt.where(Doctor.department_id == department_id)
        if statuses:
            stmt = stmt.where(Appointment.status.in_(statuses))
        return list(self.db.scalars(stmt.order_by(AppointmentSlot.start_time, Appointment.id).limit(limit)).unique())

    def expired_holds(self) -> list[Appointment]:
        return list(self.db.scalars(select(Appointment).where(
            Appointment.status == "held", Appointment.hold_expires_at < now())))

    def add(self, appt: Appointment) -> Appointment:
        self.db.add(appt)
        self.db.flush()
        return appt

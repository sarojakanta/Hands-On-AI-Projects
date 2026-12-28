"""Data access for departments, doctors and slots."""
from datetime import datetime

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload

from app.models import AppointmentSlot, Department, Doctor, Specialization


class DoctorRepository:
    def __init__(self, db: Session):
        self.db = db

    def list_departments(self) -> list[Department]:
        return list(self.db.scalars(select(Department).options(joinedload(Department.specializations)).order_by(Department.name)).unique())

    def get_department_by_name(self, name: str) -> Department | None:
        return self.db.scalar(
            select(Department).options(joinedload(Department.specializations)).where(func.lower(Department.name) == name.lower())
        )

    def get(self, doctor_id: int) -> Doctor | None:
        return self.db.scalar(
            select(Doctor).options(joinedload(Doctor.department), joinedload(Doctor.specialization))
            .where(Doctor.id == doctor_id, Doctor.is_active.is_(True))
        )

    def search(self, department_ids: set[int], name_tokens: list[str], limit: int = 20) -> list[Doctor]:
        """Doctors in any of ``department_ids`` or whose name/specialization matches a token."""
        stmt = (
            select(Doctor).join(Department).join(Specialization, Doctor.specialization_id == Specialization.id)
            .options(joinedload(Doctor.department), joinedload(Doctor.specialization))
            .where(Doctor.is_active.is_(True), Department.accepts_appointments.is_(True))
        )
        conds = []
        if department_ids:
            conds.append(Doctor.department_id.in_(department_ids))
        for tok in name_tokens:
            like = f"%{tok}%"
            conds.append(func.lower(Doctor.full_name).like(like))
            conds.append(func.lower(Specialization.name).like(like))
            conds.append(func.lower(Department.name).like(like))
        if conds:
            stmt = stmt.where(or_(*conds))
        return list(self.db.scalars(stmt.order_by(Department.name, Doctor.full_name).limit(limit)).unique())

    def next_open_slot(self, doctor_id: int, after: datetime) -> datetime | None:
        return self.db.scalar(
            select(func.min(AppointmentSlot.start_time)).where(
                AppointmentSlot.doctor_id == doctor_id, AppointmentSlot.status == "open", AppointmentSlot.start_time > after
            )
        )

    def open_slots(self, doctor_id: int, start: datetime, end: datetime, limit: int) -> list[AppointmentSlot]:
        return list(self.db.scalars(
            select(AppointmentSlot).where(
                AppointmentSlot.doctor_id == doctor_id, AppointmentSlot.status == "open",
                AppointmentSlot.start_time >= start, AppointmentSlot.start_time < end,
            ).order_by(AppointmentSlot.start_time).limit(limit)
        ))

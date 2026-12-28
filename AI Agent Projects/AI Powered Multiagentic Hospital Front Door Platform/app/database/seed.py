"""Seed synthetic hospital data. Idempotent: safe to run repeatedly.

All data is synthetic. Staff passwords come from ``DEMO_STAFF_PASSWORD``; if it is
unset a random password is generated and returned once so it can be shown to the operator.
"""
import json
import secrets
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.clock import now
from app.core.config import DATA_DIR, get_settings
from app.core.logging import get_logger
from app.models import (
    Appointment, AppointmentSlot, Department, Doctor, InsuranceProvider, Patient, RequiredDocument,
    Specialization, Staff,
)
from app.security.authentication import hash_password, new_reference

log = get_logger(__name__)
SYNTH = DATA_DIR / "synthetic_data"


def load_json(name: str):
    """Load a synthetic data file (tolerates a UTF-8 BOM)."""
    return json.loads((SYNTH / name).read_text(encoding="utf-8-sig"))


def seed_hospital(db: Session) -> None:
    """Departments, specializations and doctors."""
    for d in load_json("departments.json"):
        dept = db.scalar(select(Department).where(Department.name == d["name"]))
        if not dept:
            dept = Department(
                name=d["name"], description=d["description"], location=d["location"],
                phone_extension=d["phone_extension"], accepts_appointments=d["accepts_appointments"],
            )
            db.add(dept)
            db.flush()
        for sname in d["specializations"]:
            if not db.scalar(select(Specialization).where(Specialization.name == sname)):
                db.add(Specialization(name=sname, department_id=dept.id))
    db.flush()
    for doc in load_json("doctors.json"):
        if db.scalar(select(Doctor).where(Doctor.full_name == doc["full_name"])):
            continue
        dept = db.scalar(select(Department).where(Department.name == doc["department"]))
        spec = db.scalar(select(Specialization).where(Specialization.name == doc["specialization"]))
        db.add(Doctor(
            full_name=doc["full_name"], department_id=dept.id, specialization_id=spec.id,
            qualifications=doc["qualifications"], years_experience=doc["years_experience"],
            languages=doc["languages"], consultation_fee=doc["consultation_fee"], room=doc["room"], bio=doc["bio"],
        ))
    db.flush()


def ensure_slots(db: Session, horizon_days: int | None = None) -> int:
    """Create missing future slots from each doctor's weekly schedule. Returns count created."""
    horizon = horizon_days or get_settings().slot_horizon_days
    current = now()
    created = 0
    for sched in load_json("doctors.json"):
        doctor = db.scalar(select(Doctor).where(Doctor.full_name == sched["full_name"]))
        if not doctor:
            continue
        existing = set(db.scalars(select(AppointmentSlot.start_time).where(
            AppointmentSlot.doctor_id == doctor.id, AppointmentSlot.start_time >= current.replace(hour=0, minute=0)
        )))
        sh, sm = map(int, sched["start"].split(":"))
        eh, em = map(int, sched["end"].split(":"))
        step = timedelta(minutes=sched["slot_minutes"])
        for offset in range(horizon + 1):
            day = (current + timedelta(days=offset)).replace(hour=0, minute=0, second=0)
            if day.weekday() not in sched["days"]:
                continue
            t = day.replace(hour=sh, minute=sm)
            end = day.replace(hour=eh, minute=em)
            while t + step <= end:
                if t > current and t not in existing:
                    db.add(AppointmentSlot(doctor_id=doctor.id, start_time=t, end_time=t + step, status="open"))
                    created += 1
                t += step
    db.flush()
    return created


def seed_insurance(db: Session) -> None:
    data = load_json("insurance.json")
    for p in data["providers"]:
        prov = db.scalar(select(InsuranceProvider).where(InsuranceProvider.code == p["code"]))
        if prov:
            continue
        prov = InsuranceProvider(**p)
        db.add(prov)
        db.flush()
        for doc in data["common_documents"] + data["provider_documents"].get(p["code"], []):
            db.add(RequiredDocument(provider_id=prov.id, **doc))
    db.flush()


def seed_staff(db: Session) -> str | None:
    """Create staff accounts. Returns a generated password if none was configured."""
    configured = get_settings().demo_staff_password.get_secret_value()
    generated = None
    password = configured
    if not password:
        generated = password = secrets.token_urlsafe(12)
    hashed = hash_password(password)
    created_any = False
    for s in load_json("staff.json"):
        if not db.scalar(select(Staff).where(Staff.email == s["email"])):
            db.add(Staff(email=s["email"], full_name=s["full_name"], role=s["role"], password_hash=hashed))
            created_any = True
    db.flush()
    return generated if created_any else None


def seed_patients_and_appointments(db: Session) -> None:
    """Synthetic patients plus a few appointments (one inside the late-change window)."""
    # Demo family: everyone shares one mobile number, so patients are matched by phone + name.
    for p in load_json("patients.json"):
        if not db.scalar(select(Patient).where(Patient.phone == p["phone"], Patient.full_name == p["full_name"])):
            db.add(Patient(full_name=p["full_name"], phone=p["phone"], email=p["email"], is_synthetic=True,
                           phone_verified_at=now()))
    db.flush()
    current = now()

    def book(patient_name: str, doctor_name: str, start: datetime | None, nth_open: int = 0) -> None:
        patient = db.scalar(select(Patient).where(Patient.full_name == patient_name, Patient.is_synthetic.is_(True)))
        doctor = db.scalar(select(Doctor).where(Doctor.full_name == doctor_name))
        if db.scalar(select(Appointment).where(Appointment.patient_id == patient.id, Appointment.doctor_id == doctor.id)):
            return
        if start is not None:  # create a dedicated near-term slot
            slot = db.scalar(select(AppointmentSlot).where(
                AppointmentSlot.doctor_id == doctor.id, AppointmentSlot.start_time == start))
            if not slot:
                slot = AppointmentSlot(doctor_id=doctor.id, start_time=start, end_time=start + timedelta(minutes=30))
                db.add(slot)
                db.flush()
        else:
            slot = db.scalars(select(AppointmentSlot).where(
                AppointmentSlot.doctor_id == doctor.id, AppointmentSlot.status == "open",
                AppointmentSlot.start_time > current + timedelta(days=3),
            ).order_by(AppointmentSlot.start_time).offset(nth_open).limit(1)).first()
        if not slot or slot.status != "open":
            return
        slot.status = "booked"
        db.add(Appointment(
            reference=new_reference("APT"), patient_id=patient.id, doctor_id=doctor.id, slot_id=slot.id,
            status="confirmed", confirmed_at=current,
        ))
        db.flush()

    soon = (current + timedelta(hours=3)).replace(minute=0, second=0) + timedelta(hours=1)
    book("Ravi Kumar", "Dr. Neha Kapoor", soon)  # inside the 24h late-change window
    book("Ravi Kumar", "Dr. Manoj Pillai", None, 0)
    book("Meera Iyer", "Dr. Anika Rao", None, 0)
    book("Meera Iyer", "Dr. Sunita Das", None, 0)


def seed_all(db: Session) -> str | None:
    """Seed everything; returns a generated staff password when one was created."""
    seed_hospital(db)
    ensure_slots(db)
    seed_insurance(db)
    password = seed_staff(db)
    seed_patients_and_appointments(db)
    db.commit()
    return password

"""Data access for patients, sessions, contact verification and consent."""
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.models import ConsentRecord, ContactVerification, Patient, UserSession


class PatientRepository:
    def __init__(self, db: Session):
        self.db = db

    def get(self, patient_id: int) -> Patient | None:
        return self.db.get(Patient, patient_id)

    def by_phone(self, phone: str) -> list[Patient]:
        """Everyone registered with this number (family members may share one)."""
        return list(self.db.scalars(select(Patient).where(Patient.phone == phone).order_by(Patient.id)))

    def by_phone_and_name(self, phone: str, full_name: str) -> Patient | None:
        """The family member with this number and name (names compared case-insensitively, spaces collapsed)."""
        wanted = " ".join(full_name.split()).lower()
        return next((p for p in self.by_phone(phone) if " ".join(p.full_name.split()).lower() == wanted), None)

    def add(self, patient: Patient) -> Patient:
        self.db.add(patient)
        self.db.flush()
        return patient


class SessionRepository:
    def __init__(self, db: Session):
        self.db = db

    def get(self, session_id: str) -> UserSession | None:
        return self.db.get(UserSession, session_id)

    def add(self, s: UserSession) -> UserSession:
        self.db.add(s)
        self.db.flush()
        return s


class VerificationRepository:
    def __init__(self, db: Session):
        self.db = db

    def add(self, cv: ContactVerification) -> ContactVerification:
        self.db.add(cv)
        self.db.flush()
        return cv

    def latest_pending(self, session_id: str) -> ContactVerification | None:
        return self.db.scalar(select(ContactVerification).where(
            ContactVerification.session_id == session_id, ContactVerification.status == "pending",
        ).order_by(ContactVerification.id.desc()).limit(1))

    def last_for_session(self, session_id: str) -> ContactVerification | None:
        return self.db.scalar(select(ContactVerification).where(ContactVerification.session_id == session_id)
                              .order_by(ContactVerification.id.desc()).limit(1))

    def sends_since(self, phone: str, since: datetime) -> int:
        """Codes sent to this mobile number, across every family member who shares it."""
        return self.db.scalar(select(func.count(ContactVerification.id))
                              .join(Patient, ContactVerification.patient_id == Patient.id)
                              .where(Patient.phone == phone, ContactVerification.created_at >= since)) or 0

    def expire_pending(self, session_id: str) -> None:
        self.db.execute(update(ContactVerification).where(
            ContactVerification.session_id == session_id, ContactVerification.status == "pending",
        ).values(status="expired"))


class ConsentRepository:
    def __init__(self, db: Session):
        self.db = db

    def add(self, record: ConsentRecord) -> ConsentRecord:
        self.db.add(record)
        self.db.flush()
        return record

    def latest(self, session_id: str, purpose: str) -> ConsentRecord | None:
        return self.db.scalar(select(ConsentRecord).where(
            ConsentRecord.session_id == session_id, ConsentRecord.purpose == purpose,
        ).order_by(ConsentRecord.id.desc()).limit(1))

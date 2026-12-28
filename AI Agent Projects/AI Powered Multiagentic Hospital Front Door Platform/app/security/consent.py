"""Consent management. Contact details are processed only for purposes the visitor agreed to."""
from sqlalchemy.orm import Session

from app.models import ConsentRecord
from app.repositories.patients import ConsentRepository
from app.security.audit import audit

NOTICE_VERSION = "v1"
PURPOSES = {
    "appointment_contact": ("We use your name and mobile number only to verify you, manage this appointment and "
                            "send reminders about it."),
    "insurance_check": "We share your member ID with your insurer only to check eligibility for this visit.",
}


def notice(purpose: str) -> str:
    return PURPOSES[purpose]


def record_consent(db: Session, session_id: str, purpose: str, granted: bool, patient_id: int | None = None) -> ConsentRecord:
    if purpose not in PURPOSES:
        raise ValueError(f"Unknown consent purpose '{purpose}'")
    rec = ConsentRepository(db).add(ConsentRecord(session_id=session_id, patient_id=patient_id, purpose=purpose,
                                                  granted=granted, notice_version=NOTICE_VERSION))
    return rec


def has_consent(db: Session, session_id: str, purpose: str) -> bool:
    rec = ConsentRepository(db).latest(session_id, purpose)
    return bool(rec and rec.granted)


def audit_consent(session_id: str, purpose: str, granted: bool) -> None:
    audit("consent_recorded", actor_type="patient_session", actor_id=session_id, resource_type="consent",
          resource_id=purpose, details={"granted": granted, "notice_version": NOTICE_VERSION})

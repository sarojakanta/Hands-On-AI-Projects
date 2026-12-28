"""Anonymous patient-portal sessions and their (server-side) verification state."""
import uuid
from datetime import timedelta

from sqlalchemy.orm import Session

from app.core.clock import now
from app.core.config import get_settings
from app.core.errors import Unauthorized
from app.models import UserSession
from app.repositories.patients import PatientRepository, SessionRepository
from app.security.audit import audit
from app.security.authentication import create_token, decode_token
from app.security.authorization import Principal


class SessionService:
    def __init__(self, db: Session):
        self.db = db
        self.repo = SessionRepository(db)
        self.settings = get_settings()

    def create(self) -> tuple[UserSession, str]:
        ttl = timedelta(minutes=self.settings.session_ttl_minutes)
        s = self.repo.add(UserSession(id=uuid.uuid4().hex, expires_at=now() + ttl))
        self.db.commit()
        return s, create_token("session", s.id, ttl)

    def resolve(self, token: str) -> UserSession:
        """Validate a session token and return the live session row."""
        claims = decode_token(token, "session")
        s = self.repo.get(claims["sub"])
        if s is None or s.revoked or s.expires_at < now():
            raise Unauthorized("Session expired. Please start a new session.", code="SESSION_INVALID")
        s.last_seen_at = now()
        self.db.commit()
        return s

    def get(self, session_id: str) -> UserSession | None:
        return self.repo.get(session_id)

    @staticmethod
    def verified_patient_id(s: UserSession | None) -> int | None:
        """Patient id only while the OTP verification is still valid."""
        if s is None or s.revoked or s.verified_patient_id is None:
            return None
        if s.verification_expires_at is None or s.verification_expires_at < now():
            return None
        return s.verified_patient_id

    def principal(self, session_id: str, agent: str = "") -> Principal:
        s = self.repo.get(session_id)
        pid = self.verified_patient_id(s)
        return Principal(session_id=session_id, agent=agent, role="patient" if pid else "anonymous", patient_id=pid)

    def verification_summary(self, session_id: str) -> dict:
        s = self.repo.get(session_id)
        pid = self.verified_patient_id(s)
        if not pid:
            return {"verified": False}
        patient = PatientRepository(self.db).get(pid)
        return {"verified": True, "first_name": patient.full_name.split()[0] if patient else "",
                "expires_at": s.verification_expires_at.isoformat()}

    def end_verification(self, session_id: str) -> None:
        s = self.repo.get(session_id)
        if s:
            s.verified_patient_id = None
            s.verified_at = None
            s.verification_expires_at = None
            s.pending_patient_id = None
            self.db.commit()
            audit("verification_ended", actor_type="patient_session", actor_id=session_id)

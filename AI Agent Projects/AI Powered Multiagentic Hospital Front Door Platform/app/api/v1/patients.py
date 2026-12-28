"""Patient intake and contact verification (REST alternative to the chat flow)."""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.deps import current_session, session_principal, verified_principal
from app.database.session import get_db
from app.models import UserSession
from app.schemas.api import ContactUpdate, IntakeRequest, OtpVerifyRequest
from app.security.authorization import Principal
from app.security.rate_limit import rate_limit
from app.services.patient_service import PatientService
from app.services.session_service import SessionService

router = APIRouter(prefix="/patients", tags=["patients"])


@router.post("/intake")
def intake(body: IntakeRequest, s: UserSession = Depends(current_session), db: Session = Depends(get_db)):
    return PatientService(db).create_intake(s.id, body.full_name, body.phone, body.email, body.consent)


@router.post("/verify/request", dependencies=[Depends(rate_limit("auth"))])
def request_otp(s: UserSession = Depends(current_session), db: Session = Depends(get_db)):
    return PatientService(db).request_otp(s.id)


@router.post("/verify", dependencies=[Depends(rate_limit("auth"))])
def verify(body: OtpVerifyRequest, s: UserSession = Depends(current_session), db: Session = Depends(get_db)):
    return PatientService(db).verify_otp(s.id, body.code)


@router.get("/verification")
def verification_status(p: Principal = Depends(session_principal), db: Session = Depends(get_db)):
    return SessionService(db).verification_summary(p.session_id)


@router.get("/me")
def me(p: Principal = Depends(verified_principal), db: Session = Depends(get_db)):
    return PatientService(db).profile(p)


@router.patch("/me")
def update_me(body: ContactUpdate, p: Principal = Depends(verified_principal), db: Session = Depends(get_db)):
    return PatientService(db).update_contact(p, body.email)


@router.post("/logout")
def end_verification(s: UserSession = Depends(current_session), db: Session = Depends(get_db)):
    SessionService(db).end_verification(s.id)
    return {"verified": False}

"""Shared FastAPI dependencies: patient session, verified patient, staff, orchestrator."""
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.errors import Forbidden, ServiceUnavailable, Unauthorized
from app.database.session import get_db
from app.models import Staff, UserSession
from app.security.authorization import Principal, require_staff_permission
from app.services.session_service import SessionService
from app.services.staff_service import StaffService

bearer = HTTPBearer(auto_error=False)


def _token(creds: HTTPAuthorizationCredentials | None) -> str:
    if creds is None or creds.scheme.lower() != "bearer" or not creds.credentials:
        raise Unauthorized("Authentication required", code="AUTH_REQUIRED")
    return creds.credentials


def current_session(creds: HTTPAuthorizationCredentials | None = Depends(bearer), db: Session = Depends(get_db)) -> UserSession:
    return SessionService(db).resolve(_token(creds))


def session_principal(s: UserSession = Depends(current_session), db: Session = Depends(get_db)) -> Principal:
    return SessionService(db).principal(s.id, agent="api")


def verified_principal(p: Principal = Depends(session_principal)) -> Principal:
    if p.patient_id is None:
        raise Forbidden("Please verify your mobile number first", code="VERIFICATION_REQUIRED")
    return p


def current_staff(creds: HTTPAuthorizationCredentials | None = Depends(bearer), db: Session = Depends(get_db)) -> Staff:
    return StaffService(db).from_token(_token(creds))


def staff_with(permission: str):
    def dependency(staff: Staff = Depends(current_staff)) -> Staff:
        require_staff_permission(staff.role, permission, f"staff:{staff.id}")
        return staff
    return dependency


def orchestrator(request: Request):
    orch = getattr(request.app.state, "orchestrator", None)
    if orch is None:
        raise ServiceUnavailable("The assistant is starting up. Please try again shortly.", code="NOT_READY")
    return orch

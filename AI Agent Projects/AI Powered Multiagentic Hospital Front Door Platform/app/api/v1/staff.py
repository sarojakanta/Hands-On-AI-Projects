"""Staff authentication, capabilities, appointments view, dashboard summary and audit history."""
from datetime import date

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import current_staff, staff_with
from app.database.session import get_db
from app.models import Staff
from app.schemas.api import StaffLogin
from app.schemas.appointment import StaffAppointmentOut
from app.security.rate_limit import rate_limit
from app.services.appointment_service import AppointmentService
from app.services.staff_service import StaffService, staff_out

router = APIRouter(prefix="/staff", tags=["staff"])


@router.post("/login", dependencies=[Depends(rate_limit("auth"))])
def login(body: StaffLogin, db: Session = Depends(get_db)):
    return StaffService(db).login(body.email, body.password)


@router.get("/me")
def me(staff: Staff = Depends(current_staff)):
    return staff_out(staff)


@router.get("/appointments", response_model=list[StaffAppointmentOut])
def staff_appointments(date_from: date | None = Query(None, description="First day (default: today)"),
                       date_to: date | None = Query(None, description="Last day, inclusive (default: +13 days)"),
                       doctor_id: int | None = Query(None, ge=1),
                       department: str | None = Query(None, max_length=100),
                       status: list[str] | None = Query(None, description="e.g. confirmed, held, cancelled"),
                       limit: int = Query(300, ge=1, le=1000),
                       staff: Staff = Depends(staff_with("appointments:read")), db: Session = Depends(get_db)):
    """Today's and upcoming appointments for the front desk (admin, approver, support). Each view is audited."""
    return AppointmentService(db).staff_list(staff.id, date_from, date_to, doctor_id, department, status, limit)


@router.get("/dashboard")
def dashboard(staff: Staff = Depends(staff_with("dashboard:read")), db: Session = Depends(get_db)):
    return StaffService(db).dashboard()


@router.get("/summary")
def summary(staff: Staff = Depends(staff_with("dashboard:read")), db: Session = Depends(get_db)):
    """Role-filtered counts for the portal's side panel (aggregates only, no patient details)."""
    return StaffService(db).summary(staff)


@router.get("/audit")
def audit_history(limit: int = Query(200, ge=1, le=1000), action: str | None = Query(None, max_length=60),
                  outcome: str | None = Query(None, pattern="^(success|denied|failure)$"),
                  staff: Staff = Depends(staff_with("audit:read")), db: Session = Depends(get_db)):
    return StaffService(db).audit_log(limit, action, outcome)

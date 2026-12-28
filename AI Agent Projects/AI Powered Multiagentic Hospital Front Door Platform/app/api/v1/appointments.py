"""Appointments for the verified patient. Ownership is enforced in AppointmentService."""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.deps import verified_principal
from app.database.session import get_db
from app.schemas.appointment import AppointmentCreate, AppointmentOut, CancelRequest, RescheduleRequest
from app.security.authorization import Principal
from app.services.appointment_service import AppointmentService

router = APIRouter(prefix="/appointments", tags=["appointments"])


@router.get("", response_model=list[AppointmentOut])
def my_appointments(upcoming_only: bool = True, p: Principal = Depends(verified_principal), db: Session = Depends(get_db)):
    return AppointmentService(db).list_for_patient(p, upcoming_only)


@router.get("/{appointment_id}", response_model=AppointmentOut)
def get_appointment(appointment_id: int, p: Principal = Depends(verified_principal), db: Session = Depends(get_db)):
    return AppointmentService(db).get_owned(appointment_id, p)


@router.post("", response_model=AppointmentOut, status_code=201)
def hold(body: AppointmentCreate, p: Principal = Depends(verified_principal), db: Session = Depends(get_db)):
    """Hold a slot. Call ``/confirm`` after the patient reviews the details."""
    return AppointmentService(db).create_request(p, body.slot_id, body.visit_type)


@router.post("/{appointment_id}/confirm", response_model=AppointmentOut)
def confirm(appointment_id: int, p: Principal = Depends(verified_principal), db: Session = Depends(get_db)):
    return AppointmentService(db).confirm(p, appointment_id)


@router.post("/{appointment_id}/cancel", response_model=AppointmentOut)
def cancel(appointment_id: int, body: CancelRequest, p: Principal = Depends(verified_principal),
           db: Session = Depends(get_db)):
    """Returns 409 APPROVAL_REQUIRED inside the late-change window (use the chat flow to request approval)."""
    return AppointmentService(db).cancel(p, appointment_id, body.reason, body.approval_id)


@router.post("/{appointment_id}/reschedule", response_model=AppointmentOut)
def reschedule(appointment_id: int, body: RescheduleRequest, p: Principal = Depends(verified_principal),
               db: Session = Depends(get_db)):
    return AppointmentService(db).reschedule(p, appointment_id, body.new_slot_id, body.approval_id)

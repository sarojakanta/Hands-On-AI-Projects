"""Notifications: a patient's own message history; staff-triggered reminder job."""
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import orchestrator, staff_with, verified_principal
from app.database.session import get_db
from app.models import Staff
from app.security.audit import audit
from app.security.authorization import Principal
from app.services.notification_service import NotificationService

router = APIRouter(prefix="/notifications", tags=["notifications"])


@router.get("")
def my_notifications(p: Principal = Depends(verified_principal), db: Session = Depends(get_db)):
    return NotificationService(db).list_for_patient(p.patient_id)


@router.post("/reminders/run")
async def run_reminders(within_hours: int = Query(24, ge=1, le=72), staff: Staff = Depends(staff_with("*")),
                        orch=Depends(orchestrator)):
    """Send due appointment reminders (admin). In production this would run on a scheduler."""
    result = await orch.run_due_reminders(within_hours)
    audit("reminder_job_run", actor_type="staff", actor_id=f"staff:{staff.id}", details=result)
    return result

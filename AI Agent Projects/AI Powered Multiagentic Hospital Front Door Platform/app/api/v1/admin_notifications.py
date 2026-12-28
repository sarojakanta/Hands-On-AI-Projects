"""Admin: e-mail/SMS provider status and test messages. Admin only; never returns secrets."""
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import staff_with
from app.core.config import get_settings
from app.database.session import get_db
from app.integrations.messaging import get_gateway
from app.models import Notification, Staff
from app.services.notification_service import NotificationService, notification_out
from app.services.notification_worker import status as worker_status
from app.services.patient_service import normalize_phone, validate_email

router = APIRouter(prefix="/admin/notifications", tags=["admin"])


class TestMessage(BaseModel):
    channel: str = Field(pattern="^(sms|email)$")
    to: str = Field(min_length=3, max_length=160, description="Phone number (sms) or e-mail address (email)")


@router.get("/status")
def notification_status(_: Staff = Depends(staff_with("*")), db: Session = Depends(get_db)):
    """Which providers are active, worker health and message counts by status. No credentials, no content."""
    s, gw = get_settings(), get_gateway()
    counts = dict(db.execute(select(Notification.status, func.count(Notification.id)).group_by(Notification.status)).all())
    return {"email_provider": gw.provider_for("email"), "sms_provider": gw.provider_for("sms"),
            "email_sender": s.email_from or None, "sms_sender_configured": bool(s.twilio_from_number
                                                                                 or s.twilio_messaging_service_sid),
            "allow_list_enabled": bool(s.notify_allowed_recipients.strip()), "otp_delivery": s.otp_delivery,
            "delivery_mode": s.notification_delivery, "reminder_offsets_hours": NotificationService(db).reminder_offsets(),
            "worker": {**worker_status, "enabled": s.notification_worker_enabled}, "counts_by_status": counts}


@router.post("/test")
def send_test_message(body: TestMessage, staff: Staff = Depends(staff_with("*")), db: Session = Depends(get_db)):
    """Send one test SMS or e-mail now, through the configured provider."""
    to = normalize_phone(body.to) if body.channel == "sms" else validate_email(body.to)
    n = NotificationService(db).send_test(body.channel, to, actor_id=f"staff:{staff.id}")
    return {**notification_out(n), "provider": n.provider_name, "failure_reason": n.failure_reason}

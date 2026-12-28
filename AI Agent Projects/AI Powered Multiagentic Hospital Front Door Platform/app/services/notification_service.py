"""Patient notifications (e-mail and SMS) with queueing, retries and delivery-status tracking.

Flow: an event (confirmation, cancellation, reschedule, reminder, ...) renders its template and
queues one row per channel. The background worker (``notification_worker``) sends queued rows,
retries temporary failures with increasing waits and stops after ``NOTIFICATION_MAX_ATTEMPTS``.
With ``NOTIFICATION_DELIVERY=inline`` rows are sent at once instead (used by tests).

OTP codes and admin test messages are sent immediately and never retried; the OTP code itself
is never stored. "sent" means the provider accepted the message. Delivery is not confirmed.
"""
import html
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.clock import now
from app.core.config import get_settings
from app.core.errors import NotFound, ValidationFailed
from app.core.logging import get_logger
from app.integrations.messaging import (
    DeliveryError, MessagingGateway, PermanentDeliveryError, RecipientBlocked, get_gateway,
)
from app.models import Appointment, AppointmentSlot, Notification, Patient
from app.repositories.appointments import AppointmentRepository
from app.repositories.patients import PatientRepository
from app.security.audit import audit
from app.security.authorization import Principal, require_patient_owns
from app.security.masking import mask_email, mask_phone
from app.services.hospital_service import _profile
from app.services.notification_templates import load_templates, render

log = get_logger(__name__)

PENDING = ("queued", "retrying")
ACTIVE = ("queued", "retrying", "sending", "sent")  # an existing row in these states is not re-queued
STUCK_AFTER = timedelta(minutes=5)  # a "sending" row older than this was interrupted (e.g. restart)
APPOINTMENT_KINDS = {"confirmation", "cancellation", "reschedule", "reminder"}


def _date(ts) -> str:
    return ts.strftime("%a %d %b %Y")


def _time(ts) -> str:
    return ts.strftime("%I:%M %p")


def notification_out(n: Notification) -> dict:
    return {"id": n.id, "kind": n.kind, "channel": n.channel, "recipient": n.recipient_masked, "subject": n.subject,
            "status": n.status, "appointment_id": n.appointment_id,
            "created_at": n.created_at.isoformat(), "sent_at": n.sent_at.isoformat() if n.sent_at else None}


def _html(text: str) -> str:
    lines = "<br>\n".join(html.escape(line) for line in text.split("\n"))
    return f'<div style="font-family:Segoe UI,Arial,sans-serif;font-size:15px;line-height:1.5;color:#1f2937">{lines}</div>'


class NotificationService:
    def __init__(self, db: Session, gateway: MessagingGateway | None = None):
        self.db = db
        self.gateway = gateway or get_gateway()
        self.appointments = AppointmentRepository(db)
        self.settings = get_settings()

    # ------------------------------------------------------------ values
    @staticmethod
    def _hospital() -> dict:
        p = _profile()
        return {"hospital_name": p["name"], "hospital_address": p["address"], "hospital_phone": p["main_phone"]}

    def _appointment_values(self, appt: Appointment, patient: Patient, old: Appointment | None = None) -> dict:
        start = appt.slot.start_time
        values = {**self._hospital(), "patient_name": patient.full_name, "doctor_name": appt.doctor.full_name,
                  "department_name": appt.doctor.department.name, "room": appt.doctor.room,
                  "appointment_date": _date(start), "appointment_time": _time(start),
                  "appointment_reference": appt.reference}
        if old is not None:
            values.update(old_date=_date(old.slot.start_time), old_time=_time(old.slot.start_time))
        return values

    # ------------------------------------------------------------ sending
    def _try_send(self, n: Notification, to: str, subject: str, text: str, html_body: str | None,
                  retry: bool) -> Notification:
        """One delivery attempt. Updates status, attempt count, retry time and failure reason."""
        n.provider_name = self.gateway.provider_for(n.channel)
        n.attempt_count = (n.attempt_count or 0) + 1
        current = now()
        try:
            message_id = self.gateway.send(n.channel, to, subject, text, html_body)
            n.status, n.sent_at, n.provider_message_id = "sent", current, str(message_id)[:160]
            n.failure_reason = n.next_attempt_at = None
        except RecipientBlocked as exc:
            n.status, n.failed_at, n.failure_reason = "blocked", current, str(exc)[:200]
        except PermanentDeliveryError as exc:
            n.status, n.failed_at, n.failure_reason = "failed", current, str(exc)[:200]
        except Exception as exc:  # temporary provider problem (or an unexpected error): retry if allowed
            reason = str(exc) if isinstance(exc, DeliveryError) else f"unexpected error ({type(exc).__name__})"
            if not isinstance(exc, DeliveryError):
                log.exception("Notification %s: unexpected delivery error", n.id)
            if retry and n.attempt_count < self.settings.notification_max_attempts:
                wait = min(self.settings.notification_retry_base_seconds * 2 ** (n.attempt_count - 1), 3600)
                n.status, n.next_attempt_at, n.failure_reason = "retrying", current + timedelta(seconds=wait), reason[:200]
            else:
                n.status, n.failed_at = "failed", current
                n.failure_reason = (f"gave up after {n.attempt_count} attempts: {reason}" if retry else reason)[:200]
        self.db.commit()
        if n.status != "sent":
            log.warning("Notification %s (%s %s) %s: %s", n.id, n.kind, n.channel, n.status, n.failure_reason)
        return n

    def _still_relevant(self, n: Notification) -> str | None:
        """Reason to cancel a queued appointment message whose appointment changed, else None."""
        if n.appointment_id is None or n.kind == "test":
            return None
        appt = self.appointments.get(n.appointment_id)
        if appt is None:
            return "appointment no longer exists"
        if n.kind == "cancellation":
            return None if appt.status == "cancelled" else "appointment is no longer cancelled"
        if appt.status != "confirmed":
            return f"appointment is {appt.status}"
        if n.kind.startswith("reminder") and appt.slot.start_time <= now():
            return "appointment time has passed"
        return None

    def deliver(self, n: Notification) -> Notification:
        """Send one queued row (worker or inline mode)."""
        reason = self._still_relevant(n)
        if reason:
            n.status, n.failure_reason = "cancelled", reason[:200]
            self.db.commit()
            return n
        patient = PatientRepository(self.db).get(n.patient_id) if n.patient_id else None
        to = (patient.phone if n.channel == "sms" else patient.email) if patient else None
        if not to:
            n.status, n.failed_at, n.failure_reason = "failed", now(), "no contact details for this channel"
            self.db.commit()
            return n
        return self._try_send(n, to, n.subject, n.body, _html(n.body) if n.channel == "email" else None, retry=True)

    def _queue(self, patient: Patient, kind: str, event: str, values: dict, *, appointment_id: int | None = None,
               dedupe: str | None = None, retry_failed: bool = True) -> list[Notification]:
        """Render and queue one row per available channel. ``dedupe`` prevents duplicate messages."""
        templates = load_templates()
        rows = []
        channels = ["sms"] + (["email"] if patient.email else [])
        for channel in channels:
            msg = render(event, channel, values, templates)
            key = f"{dedupe}:{channel}" if dedupe else None
            existing = self.db.scalar(select(Notification).where(Notification.dedupe_key == key)) if key else None
            if existing is not None:
                if existing.status in ACTIVE or not retry_failed:
                    rows.append(existing)
                    continue
                # An earlier attempt failed: try the same message again (e.g. after fixing the settings).
                existing.status, existing.attempt_count, existing.next_attempt_at = "queued", 0, None
                existing.failure_reason = existing.failed_at = None
                existing.subject, existing.body = msg.subject, msg.text
                self.db.commit()
                rows.append(existing)
                continue
            n = Notification(channel=channel, kind=kind, subject=msg.subject, body=msg.text, status="queued",
                             recipient_masked=mask_phone(patient.phone) if channel == "sms" else mask_email(patient.email),
                             patient_id=patient.id, appointment_id=appointment_id, dedupe_key=key,
                             provider_name=self.gateway.provider_for(channel))
            self.db.add(n)
            try:
                self.db.commit()
            except IntegrityError:  # another process queued it first
                self.db.rollback()
                n = self.db.scalar(select(Notification).where(Notification.dedupe_key == key))
            rows.append(n)
        if self.settings.notification_delivery == "inline":
            rows = [self.deliver(n) if n.status in PENDING else n for n in rows]
        return rows

    # ------------------------------------------------------------------ OTP
    def send_otp(self, patient: Patient, code: str, session_id: str, ttl_seconds: int,
                 simulate: bool = False) -> Notification:
        """Send a one-time code at once. ``simulate`` uses the simulated provider (OTP_DELIVERY=demo)."""
        values = {**self._hospital(), "otp_code": code, "otp_minutes": str(max(1, ttl_seconds // 60))}
        text = render("otp", "sms", values).text
        stored = render("otp", "sms", {**values, "otp_code": "******"}).text  # the code is never persisted
        n = Notification(channel="sms", kind="otp", subject="Verification code", body=stored, status="queued",
                         recipient_masked=mask_phone(patient.phone), patient_id=patient.id, session_id=session_id)
        self.db.add(n)
        self.db.flush()
        if simulate:
            gateway, self.gateway = self.gateway, getattr(self.gateway, "mock", self.gateway)
            try:
                return self._try_send(n, patient.phone, n.subject, text, None, retry=False)
            finally:
                self.gateway = gateway
        return self._try_send(n, patient.phone, n.subject, text, None, retry=False)

    # --------------------------------------------------------- appointments
    def _owned_appointment(self, principal: Principal, appointment_id: int) -> tuple[Appointment, Patient]:
        appt = self.appointments.get(appointment_id)
        if appt is None:
            raise NotFound("Appointment not found", code="APPOINTMENT_NOT_FOUND")
        require_patient_owns(principal, appt.patient_id, "appointment", appt.id)
        patient = PatientRepository(self.db).get(appt.patient_id)
        return appt, patient

    def _already_sent(self, appointment_id: int, kind: str) -> list[Notification]:
        return list(self.db.scalars(select(Notification).where(
            Notification.appointment_id == appointment_id, Notification.kind == kind, Notification.status == "sent")))

    def send_appointment_confirmation(self, principal: Principal, appointment_id: int) -> list[dict]:
        appt, patient = self._owned_appointment(principal, appointment_id)
        if appt.status != "confirmed":
            raise ValidationFailed("Only confirmed appointments get a confirmation", code="INVALID_STATE")
        if appt.rescheduled_from_id:
            # The reschedule message (old and new time) is this appointment's confirmation.
            moved = list(self.db.scalars(select(Notification).where(
                Notification.appointment_id == appt.id, Notification.kind == "reschedule",
                Notification.status.in_(ACTIVE))))
            if moved:
                return [notification_out(n) for n in moved]
        sent = self._queue(patient, "confirmation", "confirmation", self._appointment_values(appt, patient),
                           appointment_id=appt.id, dedupe=f"confirmation:{appt.id}")
        audit("notification_sent", actor_type=principal.actor_type, actor_id=principal.actor_id,
              resource_type="appointment", resource_id=appt.id, details={"kind": "confirmation"})
        return [notification_out(n) for n in sent]

    def notify_appointment_change(self, kind: str, appointment_id: int, old_appointment_id: int | None = None) -> None:
        """Queue a confirmation, cancellation or reschedule message after the change was committed."""
        appt = self.appointments.get(appointment_id)
        patient = PatientRepository(self.db).get(appt.patient_id) if appt else None
        if appt is None or patient is None:
            return
        old = self.appointments.get(old_appointment_id) if old_appointment_id else None
        self._queue(patient, kind, kind, self._appointment_values(appt, patient, old), appointment_id=appt.id,
                    dedupe=f"{kind}:{appt.id}")

    def send_appointment_reminder(self, principal: Principal, appointment_id: int) -> list[dict]:
        appt, patient = self._owned_appointment(principal, appointment_id)
        if appt.status != "confirmed" or appt.slot.start_time <= now():
            raise ValidationFailed("Reminders are only sent for upcoming confirmed appointments", code="INVALID_STATE")
        sent = self._queue(patient, "reminder", "reminder", self._appointment_values(appt, patient),
                           appointment_id=appt.id, dedupe=f"reminder:{appt.id}")
        audit("notification_sent", actor_type=principal.actor_type, actor_id=principal.actor_id,
              resource_type="appointment", resource_id=appt.id, details={"kind": "reminder"})
        return [notification_out(n) for n in sent]

    def send_patient_notification(self, principal: Principal, subject: str, message: str) -> list[dict]:
        if principal.patient_id is None:
            raise ValidationFailed("Verified patient required", code="VERIFICATION_REQUIRED")
        if not message.strip() or len(message) > 600 or len(subject) > 120:
            raise ValidationFailed("Message must be 1-600 characters and subject at most 120")
        patient = PatientRepository(self.db).get(principal.patient_id)
        if patient is None:
            raise NotFound("Patient not found")
        values = {**self._hospital(), "patient_name": patient.full_name, "subject": subject, "message": message.strip()}
        sent = self._queue(patient, "general", "general", values)
        return [notification_out(n) for n in sent]

    def list_for_patient(self, patient_id: int, limit: int = 50) -> list[dict]:
        rows = self.db.scalars(select(Notification).where(Notification.patient_id == patient_id, Notification.kind != "otp")
                               .order_by(Notification.id.desc()).limit(limit))
        return [notification_out(n) for n in rows]

    def due_reminders(self, within_hours: int = 24) -> list[tuple[int, int]]:
        """(appointment_id, patient_id) for confirmed appointments starting soon that have no sent reminder."""
        current = now()
        stmt = (select(Appointment.id, Appointment.patient_id)
                .join(AppointmentSlot, Appointment.slot_id == AppointmentSlot.id)
                .where(Appointment.status == "confirmed", AppointmentSlot.start_time > current,
                       AppointmentSlot.start_time <= current + timedelta(hours=within_hours)))
        due = []
        for appt_id, patient_id in self.db.execute(stmt):
            if not self._already_sent(appt_id, "reminder"):
                due.append((appt_id, patient_id))
        return due

    # ------------------------------------------------------- worker steps
    def reminder_offsets(self) -> list[int]:
        values = {int(x) for x in self.settings.reminder_offsets_hours.split(",") if x.strip().isdigit()}
        return sorted((v for v in values if 0 < v <= 168), reverse=True)

    def schedule_due_reminders(self) -> int:
        """Queue automatic reminders (e.g. 24 h and 2 h before). Each appointment gets each reminder once.

        A reminder is skipped when the appointment was booked inside its window (the confirmation
        was just sent), and only the closest window applies (no 24 h reminder 1 hour before).
        """
        offsets = self.reminder_offsets()
        if not offsets:
            return 0
        current = now()
        rows = self.db.scalars(select(Appointment).join(AppointmentSlot, Appointment.slot_id == AppointmentSlot.id)
                               .where(Appointment.status == "confirmed", AppointmentSlot.start_time > current,
                                      AppointmentSlot.start_time <= current + timedelta(hours=offsets[0])))
        templates = load_templates()
        queued = 0
        for appt in list(rows):
            start = appt.slot.start_time
            hours_left = (start - current).total_seconds() / 3600
            offset = min(o for o in offsets if hours_left <= o)
            if appt.confirmed_at and appt.confirmed_at >= start - timedelta(hours=offset):
                continue  # booked inside this window: the confirmation covers it
            kind = f"reminder_{offset}h"
            key = f"{kind}:{appt.id}"
            if self.db.scalar(select(Notification.id).where(Notification.dedupe_key.like(f"{key}:%")).limit(1)):
                continue
            patient = PatientRepository(self.db).get(appt.patient_id)
            event = kind if kind in templates else "reminder"
            self._queue(patient, kind, event, self._appointment_values(appt, patient), appointment_id=appt.id,
                        dedupe=key, retry_failed=False)
            queued += 1
        return queued

    def recover_interrupted(self) -> int:
        """Rows left in "sending" (e.g. the app stopped mid-send) go back to the queue."""
        result = self.db.execute(update(Notification).where(
            Notification.status == "sending", Notification.updated_at < now() - STUCK_AFTER,
        ).values(status="retrying", next_attempt_at=now(), updated_at=now()))
        self.db.commit()
        return result.rowcount or 0

    def process_due(self, limit: int = 25) -> dict:
        """Send due queued/retrying rows. Each row is claimed atomically, so it is never sent twice."""
        current = now()
        ids = list(self.db.scalars(select(Notification.id).where(
            Notification.status.in_(PENDING),
            (Notification.next_attempt_at.is_(None)) | (Notification.next_attempt_at <= current),
        ).order_by(Notification.id).limit(limit)))
        stats = {"sent": 0, "retrying": 0, "failed": 0, "blocked": 0, "cancelled": 0}
        for nid in ids:
            claimed = self.db.execute(update(Notification).where(
                Notification.id == nid, Notification.status.in_(PENDING),
            ).values(status="sending", updated_at=now()))
            self.db.commit()
            if not claimed.rowcount:
                continue
            n = self.db.get(Notification, nid)
            self.db.refresh(n)
            n = self.deliver(n)
            stats[n.status] = stats.get(n.status, 0) + 1
        return stats

    # --------------------------------------------------------------- admin
    def send_test(self, channel: str, to: str, actor_id: str) -> Notification:
        """Send one test message now to ``to`` (admin). Never retried."""
        if channel not in ("sms", "email"):
            raise ValidationFailed("Channel must be sms or email", code="INVALID_CHANNEL")
        msg = render("test", channel, self._hospital())
        n = Notification(channel=channel, kind="test", subject=msg.subject or "Test message", body=msg.text,
                         status="queued", recipient_masked=mask_phone(to) if channel == "sms" else mask_email(to))
        self.db.add(n)
        self.db.flush()
        n = self._try_send(n, to, n.subject, msg.text, msg.html, retry=False)
        audit("notification_test_sent", actor_type="staff", actor_id=actor_id, resource_type="notification",
              resource_id=n.id, details={"channel": channel, "status": n.status, "provider": n.provider_name})
        return n

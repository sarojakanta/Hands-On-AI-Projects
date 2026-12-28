"""Appointment business rules: holds, confirmation, cancellation, rescheduling.

Double booking is prevented at three levels:
1. atomic compare-and-set on ``appointment_slots.status`` (open -> held/booked),
2. a partial unique index allowing one active appointment per slot,
3. duplicate/overlap checks per patient.
Authorization (ownership) is enforced here, so every caller (REST, MCP) gets it.
"""
from datetime import date, datetime, timedelta

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.clock import now
from app.core.config import get_settings
from app.core.errors import ApprovalRequired, Conflict, NotFound, ValidationFailed
from app.core.logging import get_logger
from app.models import Appointment
from app.repositories.appointments import AppointmentRepository
from app.repositories.doctors import DoctorRepository
from app.schemas.appointment import AppointmentOut, StaffAppointmentOut
from app.security.masking import mask_phone
from app.security.audit import audit
from app.security.authentication import new_reference
from app.security.authorization import Principal, require_patient_owns
from app.services.approval_service import ApprovalService

log = get_logger(__name__)


class AppointmentService:
    def __init__(self, db: Session):
        self.db = db
        self.repo = AppointmentRepository(db)
        self.settings = get_settings()

    # ----------------------------------------------------------- helpers
    def to_out(self, a: Appointment) -> AppointmentOut:
        return AppointmentOut(
            id=a.id, reference=a.reference, status=a.status, doctor_id=a.doctor_id, doctor_name=a.doctor.full_name,
            department=a.doctor.department.name, specialization=a.doctor.specialization.name, room=a.doctor.room,
            slot_id=a.slot_id, start_time=a.slot.start_time, end_time=a.slot.end_time, hold_expires_at=a.hold_expires_at,
            free_change_allowed=not self._is_late(a),
        )

    def _is_late(self, a: Appointment) -> bool:
        return a.slot.start_time - now() < timedelta(hours=self.settings.late_change_hours)

    def release_expired_holds(self) -> int:
        """Free slots whose unconfirmed holds ran out."""
        count = 0
        for appt in self.repo.expired_holds():
            appt.status = "expired"
            self.repo.transition_slot(appt.slot_id, "held", "open")
            count += 1
        if count:
            self.db.commit()
        return count

    def _load_owned(self, appointment_id: int, principal: Principal) -> Appointment:
        appt = self.repo.get(appointment_id)
        if appt is None:
            # Same response as "not yours" so ids cannot be probed.
            audit("appointment_access_denied", outcome="denied", actor_type=principal.actor_type,
                  actor_id=principal.actor_id, resource_type="appointment", resource_id=appointment_id,
                  details={"reason": "not_found"})
            raise NotFound("Appointment not found", code="APPOINTMENT_NOT_FOUND")
        require_patient_owns(principal, appt.patient_id, "appointment", appt.id)
        return appt

    def _check_new_slot(self, slot, patient_id: int, exclude_id: int | None = None) -> None:
        if slot is None or not slot.doctor.is_active:
            raise NotFound("Slot not found", code="SLOT_NOT_FOUND")
        if slot.start_time <= now() + timedelta(minutes=self.settings.booking_lead_minutes):
            raise ValidationFailed("That time is too soon or already past", code="SLOT_TOO_SOON")
        day = slot.start_time.replace(hour=0, minute=0, second=0)
        if self.repo.active_same_day(patient_id, slot.doctor_id, day, day + timedelta(days=1), exclude_id):
            raise Conflict("You already have an appointment with this doctor that day", code="DUPLICATE_APPOINTMENT")
        if self.repo.overlapping(patient_id, slot.start_time, slot.end_time, exclude_id):
            raise Conflict("You already have another appointment at that time", code="TIME_CONFLICT")

    # ---------------------------------------------------------- queries
    def list_for_patient(self, principal: Principal, upcoming_only: bool = True) -> list[AppointmentOut]:
        if principal.patient_id is None:
            raise ValidationFailed("Verified patient required", code="VERIFICATION_REQUIRED")
        self.release_expired_holds()
        return [self.to_out(a) for a in self.repo.list_for_patient(principal.patient_id, upcoming_only)]

    def get_owned(self, appointment_id: int, principal: Principal) -> AppointmentOut:
        return self.to_out(self._load_owned(appointment_id, principal))

    # ------------------------------------------------------------ staff
    STAFF_STATUSES = ("held", "confirmed", "cancelled", "completed", "no_show", "rescheduled", "expired")

    def staff_list(self, staff_id: int, date_from: date | None = None, date_to: date | None = None,
                   doctor_id: int | None = None, department: str | None = None,
                   statuses: list[str] | None = None, limit: int = 300) -> list[StaffAppointmentOut]:
        """Appointments for the staff front desk. Every view is written to the audit log.

        Defaults: from today, for 14 days. ``date_to`` is inclusive. Only the patient's name and a
        masked mobile number are returned.
        """
        today = now().date()
        start_day = date_from or today
        end_day = date_to or (start_day + timedelta(days=13))
        if end_day < start_day:
            raise ValidationFailed("The end date must not be before the start date", code="INVALID_DATE_RANGE")
        if (end_day - start_day).days > 92:
            raise ValidationFailed("Choose a date range of at most 3 months", code="INVALID_DATE_RANGE")
        bad = [s for s in statuses or [] if s not in self.STAFF_STATUSES]
        if bad:
            raise ValidationFailed(f"Unknown status: {', '.join(bad)}", code="INVALID_STATUS")
        department_id = None
        if department:
            dept = DoctorRepository(self.db).get_department_by_name(department)
            if dept is None:
                raise ValidationFailed(f"Unknown department '{department}'", code="DEPARTMENT_NOT_FOUND")
            department_id = dept.id
        self.release_expired_holds()
        start = datetime.combine(start_day, datetime.min.time())
        end = datetime.combine(end_day + timedelta(days=1), datetime.min.time())
        rows = self.repo.list_for_staff(start, end, doctor_id, department_id, statuses, max(1, min(limit, 1000)))
        out = [StaffAppointmentOut(
            id=a.id, reference=a.reference, status=a.status, start_time=a.slot.start_time, end_time=a.slot.end_time,
            doctor_id=a.doctor_id, doctor_name=a.doctor.full_name, department=a.doctor.department.name,
            room=a.doctor.room, visit_type=a.visit_type, patient_name=a.patient.full_name,
            patient_phone_masked=mask_phone(a.patient.phone), confirmed_at=a.confirmed_at, created_at=a.created_at,
        ) for a in rows]
        audit("staff_viewed_appointments", actor_type="staff", actor_id=f"staff:{staff_id}",
              resource_type="appointments", resource_id="list",
              details={"date_from": start_day.isoformat(), "date_to": end_day.isoformat(), "doctor_id": doctor_id,
                       "department": department, "statuses": statuses, "rows": len(out)})
        return out

    # --------------------------------------------------------- booking
    def create_request(self, principal: Principal, slot_id: int, visit_type: str = "consultation") -> AppointmentOut:
        """Hold a slot for the verified patient (default 10 minutes) pending their confirmation."""
        patient_id = principal.patient_id
        if patient_id is None:
            raise ValidationFailed("Verified patient required", code="VERIFICATION_REQUIRED")
        self.release_expired_holds()
        slot = self.repo.get_slot(slot_id)
        self._check_new_slot(slot, patient_id)
        if slot.status != "open" or not self.repo.transition_slot(slot_id, "open", "held"):
            self.db.rollback()
            raise Conflict("That slot is no longer available", code="SLOT_UNAVAILABLE")
        try:
            appt = self.repo.add(Appointment(
                reference=new_reference("APT"), patient_id=patient_id, doctor_id=slot.doctor_id, slot_id=slot_id,
                status="held", visit_type=visit_type, created_session_id=principal.session_id or None,
                hold_expires_at=now() + timedelta(minutes=self.settings.slot_hold_minutes)))
            self.db.commit()
        except IntegrityError:
            self.db.rollback()
            raise Conflict("That slot is no longer available", code="SLOT_UNAVAILABLE")
        audit("appointment_held", actor_type=principal.actor_type, actor_id=principal.actor_id,
              resource_type="appointment", resource_id=appt.id, details={"slot_id": slot_id})
        return self.to_out(self.repo.get(appt.id))

    def confirm(self, principal: Principal, appointment_id: int) -> AppointmentOut:
        """Confirm a held appointment. The caller must have obtained the patient's explicit confirmation."""
        appt = self._load_owned(appointment_id, principal)
        if appt.status == "confirmed":
            return self.to_out(appt)  # idempotent
        if appt.status != "held":
            raise Conflict(f"Appointment cannot be confirmed from status '{appt.status}'", code="INVALID_STATE")
        if appt.hold_expires_at and appt.hold_expires_at < now():
            self.release_expired_holds()
            raise Conflict("Your hold expired. Please choose a slot again.", code="HOLD_EXPIRED")
        if not self.repo.transition_slot(appt.slot_id, "held", "booked"):
            raise Conflict("The slot is no longer held for you", code="SLOT_UNAVAILABLE")
        appt.status = "confirmed"
        appt.confirmed_at = now()
        appt.hold_expires_at = None
        self.db.commit()
        audit("appointment_confirmed", actor_type=principal.actor_type, actor_id=principal.actor_id,
              resource_type="appointment", resource_id=appt.id)
        self._notify("confirmation", appt.id)  # queued only after the confirmation is committed
        return self.to_out(self.repo.get(appt.id))

    # ------------------------------------------------ cancel / reschedule
    def _require_free_or_approved(self, appt: Appointment, principal: Principal, approval_id: int | None,
                                  approval_type: str, extra_expect: dict | None = None) -> dict | None:
        """Late changes need an approved staff request. Returns the effective payload when one was used."""
        if not self._is_late(appt):
            return None
        if approval_id is None:
            hours = round((appt.slot.start_time - now()).total_seconds() / 3600, 1)
            raise ApprovalRequired(
                "This appointment is within the late-change window, so hospital staff must approve the change.",
                details={"hours_until_appointment": hours, "late_change_hours": self.settings.late_change_hours,
                         "approval_type": approval_type})
        expect = {"appointment_id": appt.id, **(extra_expect or {})}
        return ApprovalService(self.db).consume_for_action(approval_id, {approval_type}, appt.patient_id, expect)

    def cancel(self, principal: Principal, appointment_id: int, reason: str = "",
               approval_id: int | None = None) -> AppointmentOut:
        appt = self._load_owned(appointment_id, principal)
        if appt.status not in ("confirmed", "held"):
            raise Conflict(f"Appointment is already {appt.status}", code="INVALID_STATE")
        was_confirmed = appt.status == "confirmed"
        if was_confirmed:
            self._require_free_or_approved(appt, principal, approval_id, "late_cancellation")
        appt.status = "cancelled"
        appt.cancelled_at = now()
        appt.cancel_reason = (reason or "")[:200] or None
        self.repo.transition_slot(appt.slot_id, "booked" if appt.confirmed_at else "held", "open")
        self.db.commit()
        audit("appointment_cancelled", actor_type=principal.actor_type, actor_id=principal.actor_id,
              resource_type="appointment", resource_id=appt.id,
              details={"via_approval": approval_id, "reference": appt.reference})
        if was_confirmed:  # a released hold was never confirmed, so there is nothing to tell the patient
            self._notify("cancellation", appt.id)
        return self.to_out(self.repo.get(appt.id))

    def _notify(self, kind: str, appointment_id: int, old_appointment_id: int | None = None) -> None:
        """Queue the patient message for a committed change. Never undoes or blocks the change itself."""
        from app.services.notification_service import NotificationService  # local: avoids an import cycle

        try:
            NotificationService(self.db).notify_appointment_change(kind, appointment_id, old_appointment_id)
        except Exception:
            self.db.rollback()
            log.exception("Could not queue the %s message for appointment %s", kind, appointment_id)

    def reschedule(self, principal: Principal, appointment_id: int, new_slot_id: int,
                   approval_id: int | None = None) -> AppointmentOut:
        """Move a confirmed appointment to another slot of the same doctor, atomically."""
        old = self._load_owned(appointment_id, principal)
        if old.status != "confirmed":
            raise Conflict("Only confirmed appointments can be rescheduled", code="INVALID_STATE")
        payload = self._require_free_or_approved(old, principal, approval_id, "late_reschedule")
        if payload and payload.get("new_slot_id"):
            new_slot_id = int(payload["new_slot_id"])  # staff may modify the target slot
        self.release_expired_holds()
        slot = self.repo.get_slot(new_slot_id)
        self._check_new_slot(slot, old.patient_id, exclude_id=old.id)
        if slot.doctor_id != old.doctor_id:
            raise ValidationFailed("Rescheduling is limited to the same doctor. Please book a new appointment instead.",
                                   code="SAME_DOCTOR_ONLY")
        if slot.status != "open" or not self.repo.transition_slot(new_slot_id, "open", "booked"):
            self.db.rollback()
            raise Conflict("That slot is no longer available", code="SLOT_UNAVAILABLE")
        try:
            old.status = "rescheduled"
            self.repo.transition_slot(old.slot_id, "booked", "open")
            self.db.flush()
            new = self.repo.add(Appointment(
                reference=new_reference("APT"), patient_id=old.patient_id, doctor_id=old.doctor_id, slot_id=new_slot_id,
                status="confirmed", visit_type=old.visit_type, confirmed_at=now(), rescheduled_from_id=old.id,
                created_session_id=principal.session_id or None))
            self.db.commit()
        except IntegrityError:
            self.db.rollback()
            raise Conflict("That slot is no longer available", code="SLOT_UNAVAILABLE")
        audit("appointment_rescheduled", actor_type=principal.actor_type, actor_id=principal.actor_id,
              resource_type="appointment", resource_id=new.id,
              details={"from": old.reference, "to": new.reference, "via_approval": approval_id})
        self._notify("reschedule", new.id, old.id)
        return self.to_out(self.repo.get(new.id))

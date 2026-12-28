"""Hospital staff authentication (local accounts, OIDC-ready) and dashboard queries."""
import json
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.clock import now
from app.core.config import get_settings
from app.core.errors import Unauthorized
from app.models import (
    Appointment, AppointmentSlot, AuditLog, Conversation, HumanApproval, InsuranceVerificationRequest, Message,
    Notification, Staff, SupportTicket,
)
from app.security.audit import audit
from app.security.authentication import create_token, decode_token, get_oidc_verifier, verify_password
from app.security.authorization import staff_can
from app.services.approval_service import APPOINTMENT_EXCEPTION_TYPES, REQUIRED_ROLE, can_decide

MAX_FAILED_LOGINS = 5
LOCKOUT_MINUTES = 15
_DUMMY_HASH = "scrypt$16384$8$1$AAAAAAAAAAAAAAAAAAAAAA==$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="


def capabilities(role: str) -> dict:
    """What the staff portal should show for ``role``.

    Derived from the same permission table the backend enforces, so the UI never offers an
    action the API would refuse. The API checks every request again regardless.
    """
    return {
        "view_dashboard": staff_can(role, "dashboard:read"),
        "view_appointments": staff_can(role, "appointments:read"),
        "view_approvals": staff_can(role, "approvals:read"),
        "decide_types": [t for t in REQUIRED_ROLE if can_decide(role, t)],
        "decide_escalated": role == "admin",  # ApprovalService.decide: escalated items need an admin
        "view_tickets": staff_can(role, "tickets:read"),
        "update_tickets": staff_can(role, "tickets:update"),
        "view_insurance": staff_can(role, "insurance:read"),
        "view_audit": staff_can(role, "audit:read"),
        "manage_knowledge": staff_can(role, "knowledge:manage"),
    }


def staff_out(s: Staff) -> dict:
    return {"id": s.id, "email": s.email, "full_name": s.full_name, "role": s.role,
            "capabilities": capabilities(s.role)}


class StaffService:
    def __init__(self, db: Session):
        self.db = db

    def login(self, email: str, password: str) -> dict:
        email = (email or "").strip().lower()
        staff = self.db.scalar(select(Staff).where(func.lower(Staff.email) == email))
        current = now()
        if staff is None or not staff.is_active:
            verify_password(password, _DUMMY_HASH)  # similar timing for unknown accounts
            audit("staff_login_failed", outcome="denied", actor_type="staff", actor_id="unknown")
            raise Unauthorized("Invalid email or password", code="INVALID_CREDENTIALS")
        if staff.locked_until and staff.locked_until > current:
            audit("staff_login_locked", outcome="denied", actor_type="staff", actor_id=f"staff:{staff.id}")
            raise Unauthorized("Account temporarily locked. Try again later.", code="ACCOUNT_LOCKED")
        if not verify_password(password, staff.password_hash):
            staff.failed_logins += 1
            if staff.failed_logins >= MAX_FAILED_LOGINS:
                staff.locked_until, staff.failed_logins = current + timedelta(minutes=LOCKOUT_MINUTES), 0
            self.db.commit()
            audit("staff_login_failed", outcome="denied", actor_type="staff", actor_id=f"staff:{staff.id}")
            raise Unauthorized("Invalid email or password", code="INVALID_CREDENTIALS")
        staff.failed_logins, staff.locked_until, staff.last_login_at = 0, None, current
        self.db.commit()
        ttl = timedelta(minutes=get_settings().staff_token_ttl_minutes)
        token = create_token("staff", str(staff.id), ttl, {"role": staff.role})
        audit("staff_login", actor_type="staff", actor_id=f"staff:{staff.id}")
        return {"access_token": token, "token_type": "bearer", "expires_in": int(ttl.total_seconds()),
                "staff": staff_out(staff)}

    def from_token(self, token: str) -> Staff:
        """Resolve a staff member from a local token or (if configured) an OIDC token.

        The role always comes from the database, never from token claims.
        """
        staff = None
        try:
            claims = decode_token(token, "staff")
            staff = self.db.get(Staff, int(claims["sub"]))
        except Unauthorized:
            verifier = get_oidc_verifier()
            if verifier is None:
                raise
            claims = verifier.verify(token)
            email = str(claims.get("email", "")).lower()
            staff = self.db.scalar(select(Staff).where(func.lower(Staff.email) == email)) if email else None
        if staff is None or not staff.is_active:
            raise Unauthorized("Staff account not found or disabled", code="TOKEN_INVALID")
        return staff

    def dashboard(self) -> dict:
        def count(model, *conds):
            return self.db.scalar(select(func.count(model.id)).where(*conds)) or 0
        return {
            "pending_approvals": count(HumanApproval, HumanApproval.status.in_(("pending", "escalated"))),
            "appointment_exceptions": count(HumanApproval, HumanApproval.status.in_(("pending", "escalated")),
                                            HumanApproval.type.in_(APPOINTMENT_EXCEPTION_TYPES)),
            "insurance_queue": count(HumanApproval, HumanApproval.status.in_(("pending", "escalated")),
                                     HumanApproval.type == "insurance_exception"),
            "answer_reviews": count(HumanApproval, HumanApproval.status.in_(("pending", "escalated")),
                                    HumanApproval.type == "answer_review"),
            "open_tickets": count(SupportTicket, SupportTicket.status.in_(("open", "assigned"))),
            "critical_tickets": count(SupportTicket, SupportTicket.status.in_(("open", "assigned")),
                                      SupportTicket.priority == "critical"),
            "insurance_requests_in_review": count(InsuranceVerificationRequest,
                                                  InsuranceVerificationRequest.status == "staff_review"),
            "denied_events_24h": count(AuditLog, AuditLog.outcome == "denied",
                                       AuditLog.timestamp >= now() - timedelta(hours=24)),
        }

    def summary(self, staff: Staff) -> dict:
        """Counts for the staff portal's right-hand panel, limited to what ``staff``'s role may read.

        Aggregates only (no names, phone numbers or references), so viewing it is not an audited
        patient-data access. Each group appears only when the role holds the matching permission.
        """
        role = staff.role
        current = now()
        day_start = current.replace(hour=0, minute=0, second=0)
        day_end = day_start + timedelta(days=1)

        def count(column, *conds):
            return self.db.scalar(select(func.count(column)).where(*conds)) or 0

        out: dict = {"generated_at": current.isoformat(), "role": role}
        if staff_can(role, "approvals:read"):
            open_ = HumanApproval.status.in_(("pending", "escalated"))
            rows = self.db.execute(select(HumanApproval.type, HumanApproval.status, func.count(HumanApproval.id))
                                   .where(open_).group_by(HumanApproval.type, HumanApproval.status)).all()
            mine = sum(n for t, s, n in rows if can_decide(role, t) and (s == "pending" or role == "admin"))
            out["approvals"] = {
                "my_queue": mine,
                "pending": sum(n for _, s, n in rows if s == "pending"),
                "escalated": sum(n for _, s, n in rows if s == "escalated"),
                "appointment_exceptions": sum(n for t, _, n in rows if t in APPOINTMENT_EXCEPTION_TYPES),
                "insurance": sum(n for t, _, n in rows if t == "insurance_exception"),
                "answer_reviews": sum(n for t, _, n in rows if t == "answer_review"),
                "decided_today": count(HumanApproval.id, HumanApproval.decided_at >= day_start),
            }
        if staff_can(role, "appointments:read"):
            booked = Appointment.status.in_(("confirmed", "held", "completed", "no_show"))
            today = (AppointmentSlot.start_time >= day_start, AppointmentSlot.start_time < day_end)
            joined = select(func.count(Appointment.id)).join(AppointmentSlot, Appointment.slot_id == AppointmentSlot.id)
            next_start = self.db.scalar(
                select(func.min(AppointmentSlot.start_time)).join(Appointment, Appointment.slot_id == AppointmentSlot.id)
                .where(Appointment.status == "confirmed", AppointmentSlot.start_time >= current,
                       AppointmentSlot.start_time < day_end))
            out["appointments"] = {
                "today": self.db.scalar(joined.where(booked, *today)) or 0,
                "remaining_today": self.db.scalar(joined.where(Appointment.status == "confirmed",
                                                               AppointmentSlot.start_time >= current,
                                                               AppointmentSlot.start_time < day_end)) or 0,
                "next_7_days": self.db.scalar(joined.where(Appointment.status.in_(("confirmed", "held")),
                                                           AppointmentSlot.start_time >= current,
                                                           AppointmentSlot.start_time < day_start + timedelta(days=7)))
                or 0,
                "held_now": count(Appointment.id, Appointment.status == "held", Appointment.hold_expires_at > current),
                "booked_today": count(Appointment.id, Appointment.confirmed_at >= day_start),
                "cancelled_today": count(Appointment.id, Appointment.cancelled_at >= day_start),
                "open_slots_today": count(AppointmentSlot.id, AppointmentSlot.status == "open",
                                          AppointmentSlot.start_time >= current, AppointmentSlot.start_time < day_end),
                "doctors_today": self.db.scalar(select(func.count(func.distinct(AppointmentSlot.doctor_id)))
                                                .where(*today)) or 0,
                "next_start": next_start.isoformat() if next_start else None,
            }
        if staff_can(role, "tickets:read"):
            active = SupportTicket.status.in_(("open", "assigned"))
            out["tickets"] = {
                "open": count(SupportTicket.id, SupportTicket.status == "open"),
                "assigned": count(SupportTicket.id, SupportTicket.status == "assigned"),
                "assigned_to_me": count(SupportTicket.id, active, SupportTicket.assigned_staff_id == staff.id),
                "critical": count(SupportTicket.id, active, SupportTicket.priority == "critical"),
                "high": count(SupportTicket.id, active, SupportTicket.priority == "high"),
                "handoff_waiting": count(SupportTicket.id, active, SupportTicket.category.in_(
                    ("emergency", "handoff", "complaint", "records"))),
                "emergencies_today": count(SupportTicket.id, SupportTicket.category == "emergency",
                                           SupportTicket.created_at >= day_start),
                "created_today": count(SupportTicket.id, SupportTicket.created_at >= day_start),
                "resolved_today": count(SupportTicket.id, SupportTicket.resolved_at >= day_start),
                # Today plus the six days before it (seven calendar days).
                "resolved_7_days": count(SupportTicket.id, SupportTicket.resolved_at >= day_start - timedelta(days=6)),
            }
        if staff_can(role, "insurance:read"):
            out["insurance"] = {
                "staff_review": count(InsuranceVerificationRequest.id,
                                      InsuranceVerificationRequest.status == "staff_review"),
                "checks_today": count(InsuranceVerificationRequest.id,
                                      InsuranceVerificationRequest.created_at >= day_start),
            }
        if staff_can(role, "audit:read"):
            out["activity"] = {
                "conversations_today": count(Conversation.id, Conversation.created_at >= day_start),
                "patient_messages_today": count(Message.id, Message.role == "user", Message.created_at >= day_start),
                # SMS/e-mail accepted by the provider today (not proof of delivery), failed or blocked
                # today, and still waiting in the queue (including retries).
                "messages_sent_today": count(Notification.id, Notification.status == "sent",
                                             Notification.sent_at >= day_start),
                "messages_failed_today": count(Notification.id, Notification.status.in_(("failed", "blocked")),
                                               Notification.failed_at >= day_start),
                "messages_waiting": count(Notification.id,
                                          Notification.status.in_(("queued", "retrying", "sending"))),
                "staff_logins_today": count(AuditLog.id, AuditLog.action == "staff_login",
                                            AuditLog.timestamp >= day_start),
                "denied_events_24h": count(AuditLog.id, AuditLog.outcome == "denied",
                                           AuditLog.timestamp >= current - timedelta(hours=24)),
            }
        return out

    def audit_log(self, limit: int = 200, action: str | None = None, outcome: str | None = None) -> list[dict]:
        stmt = select(AuditLog)
        if action:
            stmt = stmt.where(AuditLog.action == action)
        if outcome:
            stmt = stmt.where(AuditLog.outcome == outcome)
        rows = self.db.scalars(stmt.order_by(AuditLog.id.desc()).limit(min(limit, 1000)))
        return [{"id": r.id, "timestamp": r.timestamp.isoformat(), "actor_type": r.actor_type, "actor_id": r.actor_id,
                 "action": r.action, "resource_type": r.resource_type, "resource_id": r.resource_id,
                 "outcome": r.outcome, "details": json.loads(r.details_json or "{}")} for r in rows]

"""Support tickets / human handoff queue."""
from sqlalchemy.orm import Session

from app.core.clock import now
from app.core.errors import Conflict, NotFound, ValidationFailed
from app.models import Staff, SupportTicket
from app.repositories.approvals import TicketRepository
from app.security.audit import audit
from app.security.authentication import new_reference
from app.security.authorization import Principal, require_staff_permission
from app.security.masking import mask_contact_pii

CATEGORIES = {"handoff", "complaint", "emergency", "appointment", "insurance", "records", "general"}
PRIORITIES = {"low", "normal", "high", "critical"}


def ticket_out(t: SupportTicket, staff_view: bool = False) -> dict:
    data = {"id": t.id, "reference": t.reference, "category": t.category, "priority": t.priority, "status": t.status,
            "subject": t.subject, "created_at": t.created_at.isoformat(),
            "resolution_note": t.resolution_note if t.status in ("resolved", "closed") else None}
    if staff_view:
        data.update({"description": t.description, "assigned_staff_id": t.assigned_staff_id,
                     "conversation_id": t.conversation_id, "has_patient": t.patient_id is not None,
                     "updated_at": t.updated_at.isoformat()})
    return data


class TicketService:
    def __init__(self, db: Session):
        self.db = db
        self.repo = TicketRepository(db)

    def create(self, principal: Principal, category: str, priority: str, subject: str, description: str = "",
               conversation_id: str | None = None) -> dict:
        if category not in CATEGORIES or priority not in PRIORITIES:
            raise ValidationFailed("Invalid ticket category or priority")
        subject = mask_contact_pii(subject.strip())[:200]
        if len(subject) < 3:
            raise ValidationFailed("Subject is too short")
        t = self.repo.add(SupportTicket(
            reference=new_reference("SUP"), session_id=principal.session_id or None, conversation_id=conversation_id,
            patient_id=principal.patient_id, category=category, priority=priority, subject=subject,
            description=mask_contact_pii(description)[:4000]))
        self.db.commit()
        audit("support_ticket_created", actor_type=principal.actor_type, actor_id=principal.actor_id,
              resource_type="ticket", resource_id=t.id, details={"category": category, "priority": priority})
        return ticket_out(t)

    def status_for_requester(self, principal: Principal, reference: str) -> dict:
        """A visitor can only see tickets raised from their own session or by their verified identity."""
        t = self.repo.get_by_reference(reference.strip().upper())
        owns = t is not None and ((t.session_id and t.session_id == principal.session_id)
                                  or (principal.patient_id and t.patient_id == principal.patient_id))
        if not owns:
            audit("ticket_access_denied", outcome="denied", actor_type=principal.actor_type,
                  actor_id=principal.actor_id, resource_type="ticket", resource_id=reference[:20])
            raise NotFound("Ticket not found", code="TICKET_NOT_FOUND")
        return ticket_out(t)

    # ---------------------------------------------------------------- staff
    def list(self, status: list[str] | None = None, category: list[str] | None = None, limit: int = 100) -> list[dict]:
        return [ticket_out(t, staff_view=True) for t in self.repo.list(status, category, limit)]

    def assign(self, staff_id: int, staff_role: str, ticket_id: int, assignee_id: int | None = None) -> dict:
        require_staff_permission(staff_role, "tickets:update", f"staff:{staff_id}")
        t = self.repo.get(ticket_id)
        if t is None:
            raise NotFound("Ticket not found", code="TICKET_NOT_FOUND")
        if t.status in ("resolved", "closed"):
            raise Conflict("Ticket is already resolved", code="INVALID_STATE")
        target = assignee_id or staff_id
        assignee = self.db.get(Staff, target)
        if assignee is None or not assignee.is_active:
            raise ValidationFailed("Assignee must be an active staff member")
        t.assigned_staff_id, t.status = target, "assigned"
        self.db.commit()
        audit("ticket_assigned", actor_type="staff", actor_id=f"staff:{staff_id}", resource_type="ticket",
              resource_id=t.id, details={"assignee": target})
        return ticket_out(t, staff_view=True)

    def resolve(self, staff_id: int, staff_role: str, ticket_id: int, note: str) -> dict:
        require_staff_permission(staff_role, "tickets:update", f"staff:{staff_id}")
        t = self.repo.get(ticket_id)
        if t is None:
            raise NotFound("Ticket not found", code="TICKET_NOT_FOUND")
        if not note or len(note.strip()) < 3:
            raise ValidationFailed("A resolution note is required", code="REASON_REQUIRED")
        t.status, t.resolution_note, t.resolved_at = "resolved", mask_contact_pii(note.strip())[:1000], now()
        if t.assigned_staff_id is None:
            t.assigned_staff_id = staff_id
        self.db.commit()
        audit("ticket_resolved", actor_type="staff", actor_id=f"staff:{staff_id}", resource_type="ticket",
              resource_id=t.id)
        return ticket_out(t, staff_view=True)

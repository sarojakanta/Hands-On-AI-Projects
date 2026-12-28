"""Data access for human approvals and support tickets."""
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.clock import now
from app.models import HumanApproval, SupportTicket


class ApprovalRepository:
    def __init__(self, db: Session):
        self.db = db

    def add(self, approval: HumanApproval) -> HumanApproval:
        self.db.add(approval)
        self.db.flush()
        return approval

    def get(self, approval_id: int) -> HumanApproval | None:
        return self.db.get(HumanApproval, approval_id)

    def list(self, status: list[str] | None = None, types: list[str] | None = None, limit: int = 100) -> list[HumanApproval]:
        stmt = select(HumanApproval)
        if status:
            stmt = stmt.where(HumanApproval.status.in_(status))
        if types:
            stmt = stmt.where(HumanApproval.type.in_(types))
        return list(self.db.scalars(stmt.order_by(HumanApproval.created_at.desc(), HumanApproval.id.desc()).limit(limit)))

    def claim_resume(self, approval_id: int, result_json: str) -> bool:
        """Atomically mark an approval as used. Returns False if it was already used."""
        res = self.db.execute(
            update(HumanApproval).where(HumanApproval.id == approval_id, HumanApproval.resumed_at.is_(None))
            .values(resumed_at=now(), resume_result_json=result_json)
        )
        return res.rowcount == 1


class TicketRepository:
    def __init__(self, db: Session):
        self.db = db

    def add(self, ticket: SupportTicket) -> SupportTicket:
        self.db.add(ticket)
        self.db.flush()
        return ticket

    def get(self, ticket_id: int) -> SupportTicket | None:
        return self.db.get(SupportTicket, ticket_id)

    def get_by_reference(self, reference: str) -> SupportTicket | None:
        return self.db.scalar(select(SupportTicket).where(SupportTicket.reference == reference))

    def list(self, status: list[str] | None = None, category: list[str] | None = None, limit: int = 100) -> list[SupportTicket]:
        stmt = select(SupportTicket)
        if status:
            stmt = stmt.where(SupportTicket.status.in_(status))
        if category:
            stmt = stmt.where(SupportTicket.category.in_(category))
        return list(self.db.scalars(stmt.order_by(SupportTicket.created_at.desc(), SupportTicket.id.desc()).limit(limit)))

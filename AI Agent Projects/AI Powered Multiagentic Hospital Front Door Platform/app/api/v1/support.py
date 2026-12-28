"""Support tickets: visitors raise them; staff work the handoff queue."""
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import orchestrator, session_principal, staff_with
from app.database.session import get_db
from app.models import Staff
from app.schemas.api import TicketAssign, TicketCreate, TicketResolve
from app.security.authorization import Principal
from app.services.ticket_service import TicketService

router = APIRouter(prefix="/support", tags=["support"])


@router.post("/tickets", status_code=201)
def create_ticket(body: TicketCreate, p: Principal = Depends(session_principal), db: Session = Depends(get_db)):
    return TicketService(db).create(p, body.category, "normal", body.subject, body.description)


@router.get("/tickets/{reference}")
def ticket_status(reference: str, p: Principal = Depends(session_principal), db: Session = Depends(get_db)):
    return TicketService(db).status_for_requester(p, reference)


@router.get("/queue")
def ticket_queue(status: list[str] | None = Query(None), category: list[str] | None = Query(None),
                 staff: Staff = Depends(staff_with("tickets:read")), db: Session = Depends(get_db)):
    return TicketService(db).list(status, category)


@router.post("/queue/{ticket_id}/assign")
async def assign(ticket_id: int, body: TicketAssign, staff: Staff = Depends(staff_with("tickets:update")),
                 orch=Depends(orchestrator)):
    """Assign through the escalation MCP server (``assign_human_agent``)."""
    return await orch.assign_ticket(staff.id, staff.role, ticket_id, body.assignee_staff_id)


@router.post("/queue/{ticket_id}/resolve")
def resolve(ticket_id: int, body: TicketResolve, staff: Staff = Depends(staff_with("tickets:update")),
            db: Session = Depends(get_db)):
    return TicketService(db).resolve(staff.id, staff.role, ticket_id, body.note)

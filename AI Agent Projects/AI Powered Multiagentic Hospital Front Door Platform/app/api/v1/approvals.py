"""Human approval queue for authorized hospital staff."""
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import orchestrator, staff_with
from app.database.session import get_db
from app.models import Staff
from app.schemas.api import DecisionRequest
from app.services.approval_service import ApprovalService, approval_out

router = APIRouter(prefix="/approvals", tags=["approvals"])


@router.get("")
def list_approvals(status: list[str] | None = Query(None), type: list[str] | None = Query(None),
                   staff: Staff = Depends(staff_with("approvals:read")), db: Session = Depends(get_db)):
    return [approval_out(a, staff_view=True) for a in ApprovalService(db).list(status, type)]


@router.get("/{approval_id}")
def get_approval(approval_id: int, staff: Staff = Depends(staff_with("approvals:read")), db: Session = Depends(get_db)):
    return approval_out(ApprovalService(db).get(approval_id), staff_view=True)


@router.post("/{approval_id}/decision")
async def decide(approval_id: int, body: DecisionRequest, staff: Staff = Depends(staff_with("approvals:read")),
                 orch=Depends(orchestrator)):
    """Approve / reject / modify / escalate. The paused workflow resumes immediately after the decision."""
    return await orch.submit_review(staff.id, staff.role, approval_id, body.decision, body.reason, body.modified_payload)


@router.post("/{approval_id}/resume")
async def resume(approval_id: int, staff: Staff = Depends(staff_with("approvals:read")), orch=Depends(orchestrator)):
    """Retry resumption of a decided request (idempotent)."""
    return await orch.resume_approval(approval_id)

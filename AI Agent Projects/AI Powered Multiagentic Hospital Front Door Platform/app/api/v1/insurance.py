"""Insurance information (public) and eligibility checks (verified patients)."""
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import staff_with, verified_principal
from app.database.session import get_db
from app.models import Staff
from app.schemas.api import EligibilityRequest
from app.security.authorization import Principal
from app.services.insurance_service import InsuranceService

router = APIRouter(prefix="/insurance", tags=["insurance"])


@router.get("/providers")
def providers(db: Session = Depends(get_db)):
    return InsuranceService(db).providers()


@router.get("/documents")
def documents(provider: str | None = Query(None, max_length=80), db: Session = Depends(get_db)):
    return InsuranceService(db).required_documents(provider)


@router.post("/eligibility")
def eligibility(body: EligibilityRequest, p: Principal = Depends(verified_principal), db: Session = Depends(get_db)):
    """Mock insurer check. An active policy is eligibility only, not approval of a claim."""
    return InsuranceService(db).check_eligibility(p, body.provider, body.member_id)


@router.get("/requests")
def requests(status: list[str] | None = Query(None), staff: Staff = Depends(staff_with("insurance:read")),
             db: Session = Depends(get_db)):
    return InsuranceService(db).list_requests(status)

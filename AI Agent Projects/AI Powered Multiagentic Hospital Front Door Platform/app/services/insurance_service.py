"""Insurance eligibility checks, required documents and staff verification.

The service never reports coverage it has not received from the insurer gateway, and an
"eligible" result means the policy is active; it is not an approval of any claim.
"""
import json
import re

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.core.errors import NotFound, ValidationFailed
from app.integrations.insurance_gateway import InsurerUnavailable, MockInsurerGateway, get_insurer_gateway
from app.models import HumanApproval, InsuranceProvider, InsuranceVerificationRequest
from app.security.audit import audit
from app.security.authentication import hmac_digest, new_reference
from app.security.authorization import Principal, require_patient_owns
from app.security.consent import record_consent

MEMBER_RE = re.compile(r"^[A-Z0-9][A-Z0-9\-]{5,19}$")
UNCERTAIN = {"pending_review", "error"}


def provider_out(p: InsuranceProvider) -> dict:
    return {"code": p.code, "name": p.name, "cashless_supported": p.cashless_supported, "helpline": p.helpline}


def request_out(r: InsuranceVerificationRequest, staff_view: bool = False) -> dict:
    data = {"reference": r.reference, "provider": r.provider.name, "provider_code": r.provider.code,
            "member_id_masked": f"****{r.member_id_last4}", "status": r.status,
            "coverage": json.loads(r.coverage_json) if r.coverage_json else None,
            "missing_documents": json.loads(r.missing_documents_json) if r.missing_documents_json else [],
            "created_at": r.created_at.isoformat()}
    if staff_view:
        data.update({"id": r.id, "gateway_reference": r.gateway_reference, "approval_id": r.approval_id})
    return data


class InsuranceService:
    def __init__(self, db: Session, gateway: MockInsurerGateway | None = None):
        self.db = db
        self.gateway = gateway or get_insurer_gateway()

    def providers(self) -> list[dict]:
        return [provider_out(p) for p in self.db.scalars(
            select(InsuranceProvider).where(InsuranceProvider.is_active.is_(True)).order_by(InsuranceProvider.name))]

    def _provider(self, code_or_name: str) -> InsuranceProvider:
        key = (code_or_name or "").strip().lower()
        for p in self.db.scalars(select(InsuranceProvider).options(joinedload(InsuranceProvider.documents))).unique():
            if key in (p.code.lower(), p.name.lower()) or (len(key) > 3 and key in p.name.lower()):
                return p
        raise NotFound("We don't have that insurer on our list of partners", code="PROVIDER_NOT_FOUND")

    def required_documents(self, provider: str | None = None) -> dict:
        if not provider:
            return {"providers": self.providers(), "documents": []}
        p = self._provider(provider)
        return {"provider": provider_out(p),
                "documents": [{"name": d.name, "description": d.description, "mandatory": d.mandatory}
                              for d in p.documents]}

    def check_eligibility(self, principal: Principal, provider: str, member_id: str) -> dict:
        if principal.patient_id is None:
            raise ValidationFailed("Verified patient required", code="VERIFICATION_REQUIRED")
        member_id = (member_id or "").strip().upper().replace(" ", "")
        if not MEMBER_RE.fullmatch(member_id):
            raise ValidationFailed("Please enter the member ID exactly as printed on your card", code="INVALID_MEMBER_ID")
        p = self._provider(provider)
        record_consent(self.db, principal.session_id, "insurance_check", True, principal.patient_id)
        req = InsuranceVerificationRequest(
            reference=new_reference("INS"), patient_id=principal.patient_id, provider_id=p.id,
            member_id_last4=member_id[-4:], member_id_hash=hmac_digest("member", p.code, member_id),
            session_id=principal.session_id or None)
        mandatory = [d.name for d in p.documents if d.mandatory]
        try:
            resp = self.gateway.check(p.code, member_id, p.cashless_supported)
            req.gateway_reference = resp.gateway_reference
            missing = [d for d in mandatory if d not in resp.documents_on_file]
            req.missing_documents_json = json.dumps(missing)
            if resp.status == "active":
                req.coverage_json = json.dumps({"plan": resp.plan_name, **resp.coverage})
                req.status = "documents_missing" if missing else "eligible"
            elif resp.status == "inactive":
                req.status = "not_eligible"
            else:
                req.status = "pending_review"
            message = resp.message
        except InsurerUnavailable:
            req.status, message = "error", "The insurer's service did not respond"
            req.missing_documents_json = json.dumps(mandatory)
        self.db.add(req)
        self.db.commit()
        audit("insurance_eligibility_checked", actor_type=principal.actor_type, actor_id=principal.actor_id,
              resource_type="insurance_request", resource_id=req.id, details={"status": req.status, "provider": p.code})
        out = request_out(req)
        out["insurer_message"] = message
        out["needs_staff_review"] = req.status in UNCERTAIN
        return out

    def _owned_request(self, principal: Principal, reference: str) -> InsuranceVerificationRequest:
        req = self.db.scalar(select(InsuranceVerificationRequest).options(joinedload(InsuranceVerificationRequest.provider))
                             .where(InsuranceVerificationRequest.reference == reference.strip().upper()))
        if req is None:
            raise NotFound("Insurance request not found", code="INSURANCE_REQUEST_NOT_FOUND")
        require_patient_owns(principal, req.patient_id, "insurance_request", req.id)
        return req

    def submit_verification(self, principal: Principal, reference: str, note: str = "",
                            conversation_id: str | None = None) -> dict:
        """Route an uncertain or disputed result to the insurance desk (human-in-the-loop)."""
        from app.services.approval_service import ApprovalService, approval_out  # avoid import cycle

        req = self._owned_request(principal, reference)
        if req.status in ("staff_review", "staff_verified", "staff_rejected"):
            return {"request": request_out(req), "approval": None, "already_submitted": True}
        approval = ApprovalService(self.db).create_from_agent(
            principal, "insurance_exception",
            f"Insurance check {req.reference} ({req.provider.name}) needs manual verification: {req.status}",
            {"insurance_reference": req.reference, "provider": req.provider.code, "result": req.status,
             "gateway_reference": req.gateway_reference, "note": note[:300],
             "missing_documents": json.loads(req.missing_documents_json or "[]")},
            priority="normal", conversation_id=conversation_id)
        req.status, req.approval_id = "staff_review", approval.id
        self.db.commit()
        return {"request": request_out(req), "approval": approval_out(approval), "already_submitted": False}

    def apply_staff_decision(self, approval: HumanApproval) -> dict:
        """Called when the insurance desk decides an ``insurance_exception`` approval."""
        payload = json.loads(approval.modified_payload_json or approval.payload_json or "{}")
        req = self.db.scalar(select(InsuranceVerificationRequest).options(joinedload(InsuranceVerificationRequest.provider))
                             .where(InsuranceVerificationRequest.approval_id == approval.id))
        if req is None or req.patient_id != approval.patient_id:
            raise NotFound("Insurance request not found", code="INSURANCE_REQUEST_NOT_FOUND")
        if approval.status in ("approved", "modified"):
            req.status = "staff_verified"
            if payload.get("missing_documents") is not None:
                req.missing_documents_json = json.dumps(payload["missing_documents"])
        elif approval.status == "rejected":
            req.status = "staff_rejected"
        self.db.commit()
        return request_out(req)

    def list_requests(self, status: list[str] | None = None, limit: int = 100) -> list[dict]:
        stmt = select(InsuranceVerificationRequest).options(joinedload(InsuranceVerificationRequest.provider))
        if status:
            stmt = stmt.where(InsuranceVerificationRequest.status.in_(status))
        rows = self.db.scalars(stmt.order_by(InsuranceVerificationRequest.id.desc()).limit(limit)).unique()
        return [request_out(r, staff_view=True) for r in rows]

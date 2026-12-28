"""Human-in-the-loop approvals: create, decide, and validate before a paused action resumes."""
import json

from sqlalchemy.orm import Session

from app.core.clock import now
from app.core.errors import Conflict, Forbidden, NotFound, ValidationFailed
from app.models import HumanApproval
from app.repositories.appointments import AppointmentRepository
from app.repositories.approvals import ApprovalRepository
from app.security.audit import audit
from app.security.authentication import new_reference
from app.security.authorization import Principal, require_patient_owns, staff_can
from app.security.masking import mask_contact_pii

# approval type -> role normally responsible
REQUIRED_ROLE = {
    "late_cancellation": "approver",
    "late_reschedule": "approver",
    "insurance_exception": "insurance_desk",
    "answer_review": "support",
    "appointment_conflict": "approver",
}
APPOINTMENT_EXCEPTION_TYPES = ["late_cancellation", "late_reschedule", "appointment_conflict"]
DECISIONS = {"approve": "approved", "reject": "rejected", "modify": "modified", "escalate": "escalated"}


def can_decide(role: str | None, approval_type: str) -> bool:
    return staff_can(role, "approvals:decide") or staff_can(role, f"approvals:decide:{approval_type}")


class ApprovalService:
    def __init__(self, db: Session):
        self.db = db
        self.repo = ApprovalRepository(db)

    def create(self, type: str, summary: str, payload: dict, *, session_id: str | None, conversation_id: str | None = None,
               patient_id: int | None = None, agent: str = "", priority: str = "normal") -> HumanApproval:
        if type not in REQUIRED_ROLE:
            raise ValidationFailed(f"Unknown approval type '{type}'")
        approval = self.repo.add(HumanApproval(
            reference=new_reference("APR"), type=type, priority=priority, summary=mask_contact_pii(summary)[:300],
            payload_json=json.dumps(payload), session_id=session_id, conversation_id=conversation_id,
            patient_id=patient_id, requested_by_agent=agent, required_role=REQUIRED_ROLE[type],
        ))
        self.db.commit()
        audit("approval_requested", actor_type="agent", actor_id=agent, resource_type="approval",
              resource_id=approval.id, details={"type": type, "priority": priority})
        return approval

    def create_from_agent(self, principal: Principal, type: str, summary: str, payload: dict,
                          priority: str = "normal", conversation_id: str | None = None) -> HumanApproval:
        """Approval requested by an agent through MCP.

        The request is validated against the principal so an agent (or a prompt-injected LLM)
        cannot file approvals for other patients' appointments or for changes that need no approval.
        Identical pending requests are de-duplicated.
        """
        if type not in REQUIRED_ROLE or priority not in ("low", "normal", "high", "critical"):
            raise ValidationFailed("Unknown approval type or priority")
        if type in ("late_cancellation", "late_reschedule", "appointment_conflict"):
            if principal.patient_id is None:
                raise ValidationFailed("Verified patient required", code="VERIFICATION_REQUIRED")
            appt = AppointmentRepository(self.db).get(int(payload.get("appointment_id") or 0))
            if appt is None:
                raise NotFound("Appointment not found", code="APPOINTMENT_NOT_FOUND")
            require_patient_owns(principal, appt.patient_id, "appointment", appt.id)
            if appt.status != "confirmed":
                raise Conflict("Appointment is not active", code="INVALID_STATE")
            if type == "late_reschedule":
                slot = AppointmentRepository(self.db).get_slot(int(payload.get("new_slot_id") or 0))
                if slot is None or slot.doctor_id != appt.doctor_id or slot.status != "open":
                    raise ValidationFailed("The requested new slot is not available", code="SLOT_UNAVAILABLE")
            payload = {k: payload[k] for k in ("appointment_id", "new_slot_id", "reason") if k in payload}
            payload["appointment_reference"] = appt.reference
            payload["doctor"] = appt.doctor.full_name
            payload["appointment_time"] = appt.slot.start_time.isoformat()
        elif type == "insurance_exception" and principal.patient_id is None:
            raise ValidationFailed("Verified patient required", code="VERIFICATION_REQUIRED")
        for existing in self.repo.list(["pending", "escalated"], [type], 200):
            if existing.patient_id == principal.patient_id and existing.session_id == principal.session_id and \
                    json.loads(existing.payload_json).get("appointment_id") == payload.get("appointment_id") and \
                    json.loads(existing.payload_json).get("question") == payload.get("question"):
                return existing
        return self.create(type, summary, payload, session_id=principal.session_id or None,
                           conversation_id=conversation_id, patient_id=principal.patient_id,
                           agent=principal.agent, priority=priority)

    def get(self, approval_id: int) -> HumanApproval:
        a = self.repo.get(approval_id)
        if not a:
            raise NotFound("Approval request not found", code="APPROVAL_NOT_FOUND")
        return a

    def list(self, status: list[str] | None = None, types: list[str] | None = None, limit: int = 100):
        return self.repo.list(status, types, limit)

    def decide(self, approval_id: int, staff_id: int, staff_role: str, decision: str, reason: str,
               modified_payload: dict | None = None) -> HumanApproval:
        """Record a staff decision. The workflow is resumed separately by the orchestrator."""
        if decision not in DECISIONS:
            raise ValidationFailed("Decision must be approve, reject, modify or escalate")
        if not reason or len(reason.strip()) < 3:
            raise ValidationFailed("A reason is required for every decision", code="REASON_REQUIRED")
        approval = self.get(approval_id)
        if not can_decide(staff_role, approval.type) or (approval.status == "escalated" and staff_role != "admin"):
            audit("approval_decision_denied", outcome="denied", actor_type="staff", actor_id=f"staff:{staff_id}",
                  resource_type="approval", resource_id=approval_id, details={"role": staff_role})
            raise Forbidden("Your role cannot decide this request", code="STAFF_FORBIDDEN")
        if approval.status not in ("pending", "escalated"):
            raise Conflict("This request has already been decided", code="ALREADY_DECIDED")
        if decision == "modify" and not modified_payload:
            raise ValidationFailed("Modified details are required for 'modify'")
        approval.status = DECISIONS[decision]
        approval.decided_by_staff_id = staff_id
        approval.decided_at = now()
        approval.decision_reason = mask_contact_pii(reason.strip())[:1000]
        if decision == "modify":
            approval.modified_payload_json = json.dumps(modified_payload)
        if decision == "escalate":
            approval.required_role = "admin"
            approval.priority = "high"
        self.db.commit()
        audit(f"approval_{decision}", actor_type="staff", actor_id=f"staff:{staff_id}", resource_type="approval",
              resource_id=approval.id, details={"type": approval.type, "role": staff_role, "reason": reason[:200]})
        return approval

    @staticmethod
    def effective_payload(approval: HumanApproval) -> dict:
        data = json.loads(approval.modified_payload_json or approval.payload_json or "{}")
        return data if isinstance(data, dict) else {}

    def consume_for_action(self, approval_id: int, expected_types: set[str], patient_id: int | None,
                           expect: dict) -> dict:
        """Validate that an approved request authorizes exactly this action, then mark it used.

        Must be called inside the same transaction as the action it authorizes so a failed
        action leaves the approval reusable. Returns the effective payload.
        """
        approval = self.repo.get(approval_id)
        if (not approval or approval.type not in expected_types or approval.status not in ("approved", "modified")
                or approval.resumed_at is not None):
            audit("approval_misuse_denied", outcome="denied", resource_type="approval", resource_id=approval_id)
            raise Forbidden("A valid staff approval is required for this action", code="APPROVAL_INVALID")
        if approval.patient_id != patient_id:
            audit("approval_misuse_denied", outcome="denied", resource_type="approval", resource_id=approval_id,
                  details={"reason": "patient_mismatch"})
            raise Forbidden("A valid staff approval is required for this action", code="APPROVAL_INVALID")
        original = json.loads(approval.payload_json or "{}")
        payload = self.effective_payload(approval)
        for key, value in expect.items():
            if original.get(key) != value:  # the approved target must be the original one
                raise Forbidden("This approval does not cover the requested change", code="APPROVAL_INVALID")
        if not self.repo.claim_resume(approval_id, json.dumps({"claimed": True})):
            raise Forbidden("This approval has already been used", code="APPROVAL_INVALID")
        return payload

    def record_resume_result(self, approval_id: int, result: dict) -> None:
        a = self.repo.get(approval_id)
        if a:
            a.resume_result_json = json.dumps(result, default=str)[:2000]
            if a.resumed_at is None:
                a.resumed_at = now()
            self.db.commit()


def approval_out(a: HumanApproval, staff_view: bool = False) -> dict:
    """Serialize an approval. Patients see status only; staff also see the payload and decision details."""
    data = {"id": a.id, "reference": a.reference, "type": a.type, "status": a.status, "priority": a.priority,
            "summary": a.summary, "created_at": a.created_at.isoformat(),
            "decided_at": a.decided_at.isoformat() if a.decided_at else None,
            "resumed": a.resumed_at is not None}
    if staff_view:
        data.update({
            "payload": json.loads(a.payload_json or "{}"),
            "modified_payload": json.loads(a.modified_payload_json) if a.modified_payload_json else None,
            "required_role": a.required_role, "requested_by_agent": a.requested_by_agent,
            "decided_by_staff_id": a.decided_by_staff_id, "decision_reason": a.decision_reason,
            "conversation_id": a.conversation_id, "has_patient": a.patient_id is not None,
            "resume_result": json.loads(a.resume_result_json) if a.resume_result_json else None,
        })
    return data

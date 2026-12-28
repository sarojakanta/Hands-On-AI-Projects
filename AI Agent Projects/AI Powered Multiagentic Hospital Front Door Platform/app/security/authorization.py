"""Authorization: principals, staff RBAC and patient-level ownership checks."""
from dataclasses import dataclass

from app.core.errors import Forbidden
from app.security.audit import audit

# Staff permissions by role. 'admin' implicitly has everything.
STAFF_PERMISSIONS: dict[str, set[str]] = {
    "admin": {"*"},
    "approver": {"approvals:read", "approvals:decide", "tickets:read", "audit:read", "dashboard:read",
                 "insurance:read", "appointments:read"},
    "support": {"tickets:read", "tickets:update", "approvals:read", "dashboard:read",
                "approvals:decide:answer_review", "appointments:read"},
    "insurance_desk": {"insurance:read", "approvals:read", "approvals:decide:insurance_exception", "dashboard:read"},
}


@dataclass(frozen=True)
class Principal:
    """Who is acting. Built by the backend; never from client- or LLM-supplied values.

    role: ``anonymous`` (no verified identity), ``patient`` (OTP verified session),
          ``staff`` or ``system`` (workflow resumption after a staff decision).
    """

    session_id: str = ""
    agent: str = ""
    role: str = "anonymous"
    patient_id: int | None = None
    staff_id: int | None = None
    staff_role: str | None = None
    approval_id: int | None = None

    @property
    def actor_type(self) -> str:
        return {"patient": "patient_session", "anonymous": "patient_session"}.get(self.role, self.role)

    @property
    def actor_id(self) -> str:
        if self.staff_id:
            return f"staff:{self.staff_id}"
        return self.session_id or self.agent


def staff_can(role: str | None, permission: str) -> bool:
    perms = STAFF_PERMISSIONS.get(role or "", set())
    return "*" in perms or permission in perms


def require_staff_permission(role: str | None, permission: str, actor_id: str = "") -> None:
    if not staff_can(role, permission):
        audit("staff_permission_denied", outcome="denied", actor_type="staff", actor_id=actor_id,
              details={"permission": permission, "role": role})
        raise Forbidden("You do not have permission for this action", code="STAFF_FORBIDDEN")


def require_patient_owns(principal: Principal, owner_patient_id: int, resource_type: str, resource_id: int | str) -> None:
    """Enforce patient-level authorization. Denials are audited and reveal nothing about the resource."""
    if principal.role == "system" and principal.approval_id:
        return  # system resumption is separately bound to an approval that names the patient
    if principal.patient_id is None or principal.patient_id != owner_patient_id:
        audit("cross_patient_access_denied", outcome="denied", actor_type=principal.actor_type,
              actor_id=principal.actor_id, resource_type=resource_type, resource_id=resource_id,
              details={"agent": principal.agent})
        raise Forbidden("You are not allowed to access this resource", code="FORBIDDEN")

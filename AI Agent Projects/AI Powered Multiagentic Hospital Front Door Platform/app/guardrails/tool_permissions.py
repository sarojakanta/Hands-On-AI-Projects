"""Tool permission matrix shared by the MCP client (pre-check) and every MCP server (enforcement).

Each tool lists which agents may call it, which principal roles are accepted and whether a
verified patient identity is required. Agents cannot call anything that is not allow-listed
for them, even if an LLM asks them to.
"""
from dataclasses import dataclass

from app.core.errors import Forbidden
from app.security.audit import audit
from app.security.authorization import Principal, staff_can

ANY = frozenset({"anonymous", "patient", "staff", "system"})
VERIFIED = frozenset({"patient", "system"})
STAFF = frozenset({"staff"})


@dataclass(frozen=True)
class ToolPolicy:
    server: str
    agents: frozenset[str]
    roles: frozenset[str] = ANY
    requires_patient: bool = False  # a verified patient_id must be present on the principal
    staff_permission: str | None = None


def _p(server: str, agents: set[str], roles=ANY, patient: bool = False, perm: str | None = None) -> ToolPolicy:
    return ToolPolicy(server, frozenset(agents), frozenset(roles), patient, perm)


TOOL_POLICIES: dict[str, ToolPolicy] = {
    # hospital
    "search_hospital_faq": _p("hospital", {"hospital_rag"}),
    "search_hospital_policy": _p("hospital", {"hospital_rag"}),
    "get_department_information": _p("hospital", {"hospital_rag", "appointment"}),
    "get_hospital_hours": _p("hospital", {"hospital_rag"}),
    "get_hospital_location": _p("hospital", {"hospital_rag"}),
    # patient
    "create_patient_intake": _p("patient", {"patient_intake"}, {"anonymous", "patient"}),
    "request_phone_otp": _p("patient", {"patient_intake"}, {"anonymous", "patient"}),
    "verify_phone_otp": _p("patient", {"patient_intake"}, {"anonymous", "patient"}),
    "get_verified_patient_profile": _p("patient", {"patient_intake", "appointment", "insurance", "followup"},
                                       VERIFIED, True),
    "update_patient_contact": _p("patient", {"patient_intake"}, {"patient"}, True),
    # appointment
    "search_doctors": _p("appointment", {"appointment"}),
    "get_doctor_details": _p("appointment", {"appointment"}),
    "get_available_slots": _p("appointment", {"appointment"}),
    "create_appointment_request": _p("appointment", {"appointment"}, {"patient"}, True),
    "confirm_appointment": _p("appointment", {"appointment"}, {"patient"}, True),
    "get_patient_appointments": _p("appointment", {"appointment", "followup"}, VERIFIED, True),
    "cancel_appointment": _p("appointment", {"appointment"}, VERIFIED, True),
    "reschedule_appointment": _p("appointment", {"appointment"}, VERIFIED, True),
    # insurance
    "check_insurance_eligibility": _p("insurance", {"insurance"}, {"patient"}, True),
    "get_required_documents": _p("insurance", {"insurance"}),
    "submit_insurance_verification": _p("insurance", {"insurance"}, VERIFIED, True),
    # notification
    "send_appointment_confirmation": _p("notification", {"appointment", "followup"}, VERIFIED, True),
    "send_appointment_reminder": _p("notification", {"followup"}, {"patient", "system"}, True),
    "send_patient_notification": _p("notification", {"followup", "escalation", "insurance", "appointment"},
                                    VERIFIED, True),
    # escalation
    "create_support_ticket": _p("escalation", {"escalation"}),
    "get_ticket_status": _p("escalation", {"escalation"}),
    "create_approval_request": _p("escalation", {"appointment", "insurance", "escalation"}),
    "assign_human_agent": _p("escalation", {"staff_console"}, STAFF, False, "tickets:update"),
    # per-type decision rights are enforced by ApprovalService.decide
    "submit_human_review": _p("escalation", {"staff_console"}, STAFF, False, "approvals:read"),
    # knowledge-base administration (hospital server owns the index); admins only
    "get_knowledge_base_stats": _p("hospital", {"staff_console"}, STAFF, False, "knowledge:manage"),
    "add_knowledge_document": _p("hospital", {"staff_console"}, STAFF, False, "knowledge:manage"),
    "remove_knowledge_document": _p("hospital", {"staff_console"}, STAFF, False, "knowledge:manage"),
    "rebuild_knowledge_base": _p("hospital", {"staff_console"}, STAFF, False, "knowledge:manage"),
}


def check_tool_permission(tool: str, principal: Principal) -> ToolPolicy:
    """Raise :class:`Forbidden` unless ``principal`` may call ``tool``. Denials are audited."""
    policy = TOOL_POLICIES.get(tool)
    reason = None
    if policy is None:
        reason = "unknown_tool"
    elif principal.agent not in policy.agents:
        reason = "agent_not_allowed"
    elif principal.role not in policy.roles:
        reason = "role_not_allowed"
    elif policy.requires_patient and principal.patient_id is None:
        reason = "patient_verification_required"
    elif policy.staff_permission and (principal.staff_id is None
                                      or not staff_can(principal.staff_role, policy.staff_permission)):
        reason = "staff_permission_denied"
    if reason:
        audit("tool_permission_denied", outcome="denied", actor_type=principal.actor_type, actor_id=principal.actor_id,
              resource_type="mcp_tool", resource_id=tool, details={"agent": principal.agent, "reason": reason})
        code = "VERIFICATION_REQUIRED" if reason == "patient_verification_required" else "TOOL_FORBIDDEN"
        raise Forbidden(f"Tool '{tool}' is not permitted ({reason})", code=code)
    assert policy is not None
    return policy


def tools_for_server(server: str) -> set[str]:
    return {t for t, p in TOOL_POLICIES.items() if p.server == server}

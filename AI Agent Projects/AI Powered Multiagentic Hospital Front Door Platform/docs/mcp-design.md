# MCP design

MCP is the integration layer between agents and backend capabilities. The official Python SDK (`mcp`, FastMCP
servers, `ClientSession` over stdio) is used, and each server is a separate process. MCP replaces neither LangGraph
orchestration nor the business services: servers are thin adapters over `app/services`.

```mermaid
flowchart LR
  subgraph API process
    AG[Agent] --> AT[AgentTools]
    AT --> GW[ToolGateway<br/>builds Principal from server-side session]
    GW --> CL[MCPClient<br/>pre-check permissions<br/>mint capability token]
  end
  CL -- stdio JSON-RPC --> S1[hospital_server]
  CL -- stdio --> S2[patient_server]
  CL -- stdio --> S3[appointment_server]
  CL -- stdio --> S4[insurance_server]
  CL -- stdio --> S5[notification_server]
  CL -- stdio --> S6[escalation_server]
  subgraph each server process
    W["@mcp_tool wrapper:<br/>1 verify token (signature, expiry, typ=mcp, tool binding)<br/>2 tool permission matrix<br/>3 DB session scope<br/>4 structured result / error<br/>5 log tool, agent, outcome (no arguments)"] --> SVC[Service layer<br/>ownership, RBAC, business rules, audit]
  end
```

## Discovery and invocation

`MCPClient.start()` spawns `python -m app.mcp.servers.<name>_server`, runs `initialize` and `tools/list`, and
builds a tool → server map from the discovered tools. `call_tool(tool, arguments, principal)` sends `tools/call`.
`tests/integration/test_mcp.py` checks discovery, input schemas, invocation, structured errors, bypass attempts
directly against a server session, and a concurrent double-booking race.

## Capability tokens

Every tool has an `auth_token` argument. The backend mints it per call (`mint_token`) as an HS256 JWT:

| Claim | Meaning |
|---|---|
| `typ` = `mcp` | cannot be confused with session or staff tokens |
| `tool` | the one tool it may be used for |
| `agent` | calling agent (checked against the allow-list) |
| `role` | `anonymous`, `patient`, `staff` or `system` |
| `pid` | verified patient id: present only while the session's OTP verification is valid |
| `stf`, `srl` | staff id and role (staff console only) |
| `apr` | approval id for a resumed workflow (`SystemGrant`) |
| `exp` | 60 seconds |

Patient identity is **never** a tool argument (the schemas have no `patient_id`). An LLM cannot produce a valid
token, and a client cannot raise its privileges by passing ids.

## Tools and permissions

| Server | Tool | Agents | Roles | Verified patient |
|---|---|---|---|---|
| hospital | `search_hospital_faq`, `search_hospital_policy`, `get_hospital_hours`, `get_hospital_location` | hospital_rag | any | no |
| hospital | `get_department_information` | hospital_rag, appointment | any | no |
| patient | `create_patient_intake`, `request_phone_otp`, `verify_phone_otp` | patient_intake | anonymous, patient | no (acts on the token's session) |
| patient | `get_verified_patient_profile` | intake, appointment, insurance, followup | patient, system | yes |
| patient | `update_patient_contact` | patient_intake | patient | yes |
| appointment | `search_doctors`, `get_doctor_details`, `get_available_slots` | appointment | any | no |
| appointment | `create_appointment_request`, `confirm_appointment` | appointment | patient | yes |
| appointment | `get_patient_appointments` | appointment, followup | patient, system | yes |
| appointment | `cancel_appointment`, `reschedule_appointment` | appointment | patient, system | yes (+ approval inside 24 h) |
| insurance | `get_required_documents` | insurance | any | no |
| insurance | `check_insurance_eligibility` | insurance | patient | yes |
| insurance | `submit_insurance_verification` | insurance | patient, system | yes |
| notification | `send_appointment_confirmation` | appointment, followup | patient, system | yes |
| notification | `send_appointment_reminder` | followup | patient, system | yes |
| notification | `send_patient_notification` | followup, escalation, insurance, appointment | patient, system | yes |
| escalation | `create_support_ticket`, `get_ticket_status` | escalation | any | no (ticket status: own session only) |
| escalation | `create_approval_request` | appointment, insurance, escalation | any | validated per type |
| escalation | `assign_human_agent` | staff_console | staff (`tickets:update`) | no |
| escalation | `submit_human_review` | staff_console | staff (per-type decision rights in `ApprovalService`) | no |

`request_phone_otp` and `create_approval_request` were added beyond the original tool list. OTP needs a separate
send step, and agents need a way to pause a workflow for staff.

The matrix lives in `app/guardrails/tool_permissions.py`. The client checks it first (a fast fail) and every
server checks it again (enforcement). Denials are audited as `tool_permission_denied`.

## Result envelope

```json
{"ok": true,  "data": {"appointment": {"id": 12, "status": "held", "...": "..."}}}
{"ok": false, "error": {"code": "APPROVAL_REQUIRED", "message": "…", "details": {"approval_type": "late_cancellation"}, "status": 409}}
```

Error codes are stable (`TOKEN_INVALID`, `TOKEN_EXPIRED`, `TOOL_FORBIDDEN`, `VERIFICATION_REQUIRED`, `FORBIDDEN`,
`SLOT_UNAVAILABLE`, `APPROVAL_REQUIRED`, `APPROVAL_INVALID`, `VALIDATION_FAILED`, `MCP_UNAVAILABLE`, …).
Unexpected exceptions become `INTERNAL_ERROR` without internals. Pydantic schema violations (for example
`limit=500`) are rejected by FastMCP and mapped to `VALIDATION_FAILED`.

## Logging

Servers log `tool=<name> agent=<agent> outcome=<code> ms=<n>` to `data/logs/mcp-<server>.log`. Arguments
are never logged, and the root log filter additionally redacts secrets, e-mails and phone numbers.

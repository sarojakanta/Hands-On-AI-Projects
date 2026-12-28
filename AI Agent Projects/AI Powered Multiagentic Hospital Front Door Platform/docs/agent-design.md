# Agent design

## LangGraph workflow

```mermaid
flowchart LR
  START --> guard
  guard -- emergency --> emergency --> finalize
  guard -- prompt injection --> finalize
  guard -- medical advice / records --> safety --> finalize
  guard -- ok --> supervisor
  supervisor --> patient_intake & hospital_rag & appointment & insurance & followup & escalation
  patient_intake & hospital_rag & appointment & insurance & followup & escalation -- next_agent --> patient_intake & appointment & insurance & followup
  patient_intake & hospital_rag & appointment & insurance & followup & escalation --> finalize --> END
```

Code: `app/orchestrator/graph.py` (graph), `supervisor.py` (routing), `routing.py` (rules), `state.py`,
`tools.py` (tool gateway), `engine.py` (turn handling, persistence and approval resumption).

### State (`ConversationState`)

| Key | Lifetime | Purpose |
|---|---|---|
| `conversation_id`, `session_id` | turn | identity of the conversation (session-bound) |
| `message`, `action` | turn | free text or a structured UI action (button) |
| `intent`, `intent_source`, `intent_confidence` | persisted (`intent`) | routing result and how it was decided |
| `next_agent`, `hops`, `agent_trace` | turn | explicit transitions, capped at 4 agent hops |
| `status` | turn | `completed`, `awaiting_input`, `awaiting_verification`, `awaiting_confirmation`, `awaiting_approval`, `escalated`, `blocked`, `error` |
| `tool_calls` | turn | tool name, ok flag and error code for every MCP call |
| `workflow` | persisted | stage machine (`selecting_doctor`, `awaiting_otp`, `awaiting_booking_confirmation`, …) plus selections |
| `verification` | persisted | verified flag and first name (the authoritative state is server-side in `user_sessions`) |
| `approval`, `handoff` | persisted | pending staff approval / support ticket |
| `flags` | turn | emergency, medical_advice, records_request, injection |

Persisted keys are stored in `conversations.state_json` after every turn.

### Routing precedence (supervisor)

1. Structured UI action, mapped to its owning agent (`ACTION_TO_AGENT`).
2. Active workflow stage (for example `awaiting_otp` goes to Patient Intake). A clear topic switch is honoured.
3. Deterministic intent rules (`routing.RULES`).
4. Optional LLM classification, only when no rule matched. The output is constrained to the intent list, and the visitor text is passed as `<untrusted_data>`.
5. Default: Hospital RAG agent. It answers from documents or says it cannot verify the answer.

`tests/agent_evaluation/test_routing_eval.py` holds a labelled set of utterances and requires 100% routing accuracy.

## Agents

| Agent | Responsibilities | MCP tools it may call |
|---|---|---|
| Patient Intake | Minimum contact details (name, mobile, optional e-mail), consent, simulated OTP. Never asks about symptoms. Hands back to `resume_agent`. | `create_patient_intake`, `request_phone_otp`, `verify_phone_otp`, `get_verified_patient_profile`, `update_patient_contact` |
| Hospital RAG | Grounded answers with sources from approved documents; location from the hospital profile; "cannot verify" with an offer of human help | `search_hospital_faq`, `search_hospital_policy`, `get_department_information`, `get_hospital_hours`, `get_hospital_location` |
| Appointment | Doctor search, slots, hold → patient confirmation → confirm, cancel, reschedule, late-change approval requests, resumption after staff decisions | `search_doctors`, `get_doctor_details`, `get_available_slots`, `create_appointment_request`, `confirm_appointment`, `get_patient_appointments`, `cancel_appointment`, `reschedule_appointment`, `send_appointment_confirmation`, `send_patient_notification`, `create_approval_request`, `get_department_information` |
| Insurance | Partner insurers, required documents, eligibility via mock insurer, missing documents, uncertain results to the insurance desk | `get_required_documents`, `check_insurance_eligibility`, `submit_insurance_verification`, `send_patient_notification`, `create_approval_request` |
| Follow-up | Reminders on request; scheduled reminders run via `Orchestrator.run_due_reminders` | `get_patient_appointments`, `send_appointment_reminder`, `send_appointment_confirmation`, `send_patient_notification` |
| Escalation | Handoff and complaint tickets, emergency tickets (critical), staff review of unanswered questions, ticket status | `create_support_ticket`, `get_ticket_status`, `create_approval_request`, `send_patient_notification` |

The allow-list is defined once in `app/guardrails/tool_permissions.py`. It is checked by the MCP client before a
call and enforced again by every MCP server.

## Booking workflow (scenario 3)

```mermaid
stateDiagram-v2
  [*] --> selecting_doctor: search_doctors
  selecting_doctor --> selecting_slot: select_doctor → get_available_slots
  selecting_slot --> awaiting_intake: select_slot (not verified) → handoff to Patient Intake
  awaiting_intake --> awaiting_otp: create_patient_intake + request_phone_otp
  awaiting_otp --> awaiting_booking_confirmation: verify_phone_otp → resume Appointment → create_appointment_request (hold 10 min)
  selecting_slot --> awaiting_booking_confirmation: select_slot (verified)
  awaiting_booking_confirmation --> [*]: "yes" → confirm_appointment + send_appointment_confirmation
  awaiting_booking_confirmation --> selecting_slot: "no" → hold released
```

Patient confirmation (reviewing and confirming a booking) is separate from staff approval (an authorized staff member
deciding an exception).

## Human-in-the-loop

| Approval type | Raised by | Decided by (role) | On approval |
|---|---|---|---|
| `late_cancellation` | Appointment agent when cancellation is < 24 h before the visit | approver / admin | appointment cancelled with the approval as authority |
| `late_reschedule` | Appointment agent | approver / admin | appointment moved (staff may *modify* the target slot) |
| `insurance_exception` | Insurance agent for pending / failed insurer checks | insurance_desk / approver / admin | request marked `staff_verified` and the patient told which documents to bring |
| `answer_review` | Escalation agent when RAG could not verify an answer and the visitor asked for help | support / approver / admin | staff answer posted into the conversation |

Decisions are `approve`, `reject`, `modify` (with changed payload) or `escalate` (an admin must decide). A reason is
mandatory. The staff member, decision, timestamp and reason are stored on the approval and in the audit log.
`Orchestrator.resume_approval` runs the graph again with an internal `approval_resolved` action and a `SystemGrant`.
The grant authorizes exactly that approval for exactly that patient, and the approval is consumed atomically, so it
can be used only once.

## Safety

* Emergency language is detected before any other processing. Guidance (112, the hospital emergency line, ED location) is returned immediately and a critical ticket is created. Ticket failure never blocks the guidance.
* Diagnosis, prescription, dosing and report-interpretation requests get a fixed limitation message plus an offer to book with a suggested department. No RAG or LLM call is made for them.
* Protected records (lab reports, prescriptions, medical records) are never served; the assistant explains how to get them securely.
* LLM-generated text passes output validation (clinical claims, secrets, prompt leakage, unknown URLs) and falls back to extractive answers.

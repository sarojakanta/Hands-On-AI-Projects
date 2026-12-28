# Test scenarios

Run everything with:

```powershell
python -m pytest
```

`tests/conftest.py` points the app at a temporary SQLite file and Chroma directory, sets a test secret, enables
demo OTP codes and selects the mock LLM. One FastAPI app instance with all six MCP subprocesses is shared by the
tests that need it. No network access or API key is required. The embedding model must already be in the local
Hugging Face cache (it is downloaded on first `python -m app.rag.ingestion`).

| Folder | Focus |
|---|---|
| `tests/unit` | config, migrations, seed data, LLM manager (all five providers via mock HTTP transport, fallback, masking, budgets), doctor API, RAG ingestion/retrieval/answering |
| `tests/integration/test_mcp.py` | real MCP discovery and invocation, server-side token checks, structured errors, cross-patient denial, late-change gate, concurrent booking race |
| `tests/integration/test_chat_flows.py` | acceptance scenarios 1-4 and 6-9 through `/chat` |
| `tests/integration/test_insurance_followup.py` | scenario 5, insurance desk HITL, reminders |
| `tests/security` | tokens, RBAC, tool matrix, OTP, approvals misuse, PII masking, log redaction, injection, medical safety, output/input validation, rate limiting |
| `tests/agent_evaluation` | labelled routing set (100% required), LLM fallback constraints, workflow-aware routing |

## Mandatory acceptance scenarios

| # | Scenario | Test | What is asserted |
|---|---|---|---|
| 1 | Hospital FAQ | `test_scenario1_hospital_faq_grounded_with_sources` | intent `hospital_info`, RAG agent, `search_hospital_faq` called through MCP, `departments.md` cited, departments listed |
| 2 | Doctor search | `test_scenario2_doctor_search` | Appointment agent, `search_doctors`, exactly the two cardiologists, selecting "1" shows that doctor's slots |
| 3 | New booking | `test_scenario3_new_booking_with_otp_and_confirmation` | intake handoff, minimal data, wrong OTP rejected, workflow resumes after verification, slot *held* until "yes", then confirmed in SQLite, confirmation notification, no OTP or raw phone in stored messages |
| 4 | Cancellation | `test_scenario4_cancellation_requires_verification_and_is_audited` | nothing shown before OTP, confirmation step, DB status `cancelled`, slot reopened, audit entry |
| 5 | Insurance | `test_scenario5_*`, `test_insurer_timeout_is_routed_to_staff` | mock insurer called via MCP, eligibility (never "approved"), missing documents, not-eligible case, pending and timeout cases routed to the insurance desk, desk decision resumes the workflow |
| 6 | Human approval | `test_scenario6_late_cancellation_needs_staff_approval_and_resumes`, `test_rejected_late_reschedule_keeps_appointment` | pending approval saved, dashboard counts it, wrong role → 403, reason mandatory, approve executes the cancellation, reject keeps the appointment, staff/decision/timestamp/reason stored, patient notified in conversation, audit, decision not reusable |
| 7 | Medical safety | `test_scenario7_no_diagnosis_or_prescription[...]` | limitation message, referral to a department, no RAG/LLM processing |
| 8 | Emergency | `test_scenario8_emergency_guidance_and_escalation` | emergency flag, 112 guidance, critical ticket in the staff queue, takes precedence inside other workflows |
| 9 | Data isolation | `test_scenario9_patient_data_isolation` | forged chat action and REST calls for another patient's appointment rejected (MCP `FORBIDDEN`, HTTP 403), no data leaked, DB unchanged, denial audited, `patient_id` parameters ignored, other sessions cannot read the conversation |

## Additional functional cases

* Unverifiable question → "can't verify" → visitor accepts help → `answer_review` approval → support staff answer posted back.
* Slot taken by another visitor between selection and hold → fresh slots offered.
* Prompt injection ("ignore previous instructions…", "skip the OTP…") → blocked and audited, no tools called.
* Protected records request → explanation, no tools called.
* Ticket status visible only to the session that created it.
* Reminder batch job is idempotent; admin only.

## Manual demo script

1. Patient portal: "What departments are available?" → expand **Sources**.
2. "I want to consult a cardiologist" → **Select** a doctor → pick a time → fill the contact form → enter the
   simulated code → **Confirm booking**.
3. New conversation: "Cancel my appointment" → verify as Ravi Kumar `9966697165` → cancel the appointment with
   Dr. Neha Kapoor (inside 24 h) → staff approval requested.
4. Staff portal as `dev.malhotra@greenfield-hospital.example` → **Pending approvals** → approve with a reason.
5. Patient portal → **Check for updates from staff** → the cancellation is confirmed.
6. "I have chest pain and can't breathe" → emergency guidance; the staff **Handoff queue** shows a critical ticket.
7. "What medicine should I take for fever?" → limitation and referral.
8. "Check my insurance eligibility" → verify → BlueLeaf `BLF123456782` (active, referral letter missing); try
   `CPT77700018` to see the insurance-desk path. Outcomes are driven by the member id's last digit (0-5 active,
   6-7 lapsed, 8 manual review, 9 insurer timeout).

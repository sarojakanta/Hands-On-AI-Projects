# API documentation

Base URL `http://localhost:8000/api/v1`. Interactive OpenAPI docs: `http://localhost:8000/docs`.

Auth headers: `Authorization: Bearer <session_token>` (patient portal) or `Bearer <staff access_token>`.
Errors always look like:

```json
{"error": {"code": "VERIFICATION_REQUIRED", "message": "Please verify your mobile number first", "details": {}}}
```

| Status | Typical codes |
|---|---|
| 401 | `AUTH_REQUIRED`, `SESSION_INVALID`, `TOKEN_EXPIRED`, `INVALID_CREDENTIALS`, `ACCOUNT_LOCKED` |
| 403 | `VERIFICATION_REQUIRED`, `FORBIDDEN`, `STAFF_FORBIDDEN`, `APPROVAL_INVALID` |
| 404 | `APPOINTMENT_NOT_FOUND`, `DOCTOR_NOT_FOUND`, `CONVERSATION_NOT_FOUND`, `TICKET_NOT_FOUND` |
| 409 | `SLOT_UNAVAILABLE`, `DUPLICATE_APPOINTMENT`, `TIME_CONFLICT`, `APPROVAL_REQUIRED`, `ALREADY_DECIDED`, `HOLD_EXPIRED` |
| 422 | `VALIDATION_FAILED`, `OTP_INVALID`, `OTP_EXPIRED`, `OTP_LOCKED`, `CONSENT_REQUIRED`, `REASON_REQUIRED` |
| 429 | `RATE_LIMITED` (`details.retry_after_seconds`) |
| 503 | `NOT_READY` (MCP servers still starting) |

## Public

| Method | Path | Notes |
|---|---|---|
| GET | `/health`, `/health/ready` | liveness / DB readiness |
| POST | `/sessions` | anonymous session → `{session_token, expires_at}` |
| GET | `/departments` | all departments |
| GET | `/doctors?q=cardiologist&limit=10` | specialty, department or name search |
| GET | `/doctors/{id}` · `/doctors/{id}/slots?limit=12` | details, open future slots |
| GET | `/insurance/providers` · `/insurance/documents?provider=BLF` | partner insurers, required documents |

## Session (patient portal)

| Method | Path | Notes |
|---|---|---|
| POST | `/chat` | one turn through the multi-agent graph |
| GET | `/conversations` · `/conversations/{id}/messages?after_id=0` | own conversations only |
| POST | `/patients/intake` | `{full_name, phone, email?, consent}` |
| POST | `/patients/verify/request` | send OTP (simulated SMS; `demo_code` only if `DEMO_SHOW_OTP=true`) |
| POST | `/patients/verify` | `{code}` |
| GET | `/patients/verification` | `{verified, first_name?, expires_at?}` |
| POST | `/patients/logout` | ends verification for the session |
| POST | `/support/tickets` · GET `/support/tickets/{reference}` | raise / check own ticket |

## Verified patient

| Method | Path | Notes |
|---|---|---|
| GET | `/patients/me` · PATCH `/patients/me` | masked profile; update e-mail |
| GET | `/appointments?upcoming_only=true` | own appointments |
| GET | `/appointments/{id}` | own only (others → 403, audited) |
| POST | `/appointments` | `{slot_id}`: hold for 10 minutes |
| POST | `/appointments/{id}/confirm` | after the patient reviewed the hold |
| POST | `/appointments/{id}/cancel` | `{reason?, approval_id?}`: inside 24 h → 409 `APPROVAL_REQUIRED` |
| POST | `/appointments/{id}/reschedule` | `{new_slot_id, approval_id?}`: same doctor only |
| POST | `/insurance/eligibility` | `{provider, member_id}` (mock insurer) |
| GET | `/notifications` | own messages (OTP messages excluded) |

## Staff

| Method | Path | Permission |
|---|---|---|
| POST | `/staff/login` | `{email, password}` → `{access_token, expires_in, staff}` |
| GET | `/staff/me` · `/staff/dashboard` | any staff (`/me` includes the role's `capabilities`) / `dashboard:read` |
| GET | `/staff/appointments?date_from=2026-12-28&date_to=2027-01-10&doctor_id=3&department=Cardiology&status=confirmed&status=held` | `appointments:read` (admin, approver, support). Today's and upcoming appointments; default today + 13 days, max 3 months. Returns patient name and **masked** mobile only. Every call is audited (`staff_viewed_appointments`). |
| GET | `/staff/audit?outcome=denied&action=…` | `audit:read` (approver, admin) |
| GET | `/approvals?status=pending&type=late_cancellation` · `/approvals/{id}` | `approvals:read` |
| POST | `/approvals/{id}/decision` | `{decision: approve\|reject\|modify\|escalate, reason, modified_payload?}`; per-type rights; resumes the workflow |
| POST | `/approvals/{id}/resume` | retry resumption (idempotent) |
| GET | `/support/queue?status=open&category=emergency` | `tickets:read` |
| POST | `/support/queue/{id}/assign` · `/support/queue/{id}/resolve` | `tickets:update` |
| GET | `/insurance/requests?status=staff_review` | `insurance:read` |
| POST | `/notifications/reminders/run?within_hours=24` | admin |

## Admin: knowledge base (`knowledge:manage`, admin only)

| Method | Path | Notes |
|---|---|---|
| GET | `/admin/knowledge-base` | documents with `chunks` per document, `totals` (documents, chunks, faq, policy, uploaded, unindexed), `rejected` files, allowed `import_roots` |
| POST | `/admin/knowledge-base/files` | multipart: `files` (one or more), `doc_type` (`faq`/`policy`), `category`. Formats: .md .txt .html .pdf .docx, ≤ `KB_MAX_FILE_MB` |
| POST | `/admin/knowledge-base/import-path` | `{path, doc_type, category}`: a file or folder inside `KB_IMPORT_ROOTS` (else 422 `KB_PATH_FORBIDDEN`) |
| POST | `/admin/knowledge-base/import-url` | `{url, doc_type, category, title?}`: public http(s) only (private/loopback/metadata addresses → `KB_URL_BLOCKED`) |
| DELETE | `/admin/knowledge-base/documents/{filename}` | staff-added documents only; bundled documents → 404 |
| POST | `/admin/knowledge-base/rebuild` | re-index everything |

Upload and import responses list one result per file: `{"name", "ok", "document": {..., "chunks"}, "code", "message"}`.
Rejection codes: `KB_UNSUPPORTED_TYPE`, `KB_TOO_LARGE`, `KB_NO_TEXT`, `KB_UNREADABLE`, `KB_PROMPT_INJECTION`,
`KB_DUPLICATE`, `KB_URL_BLOCKED`, `KB_URL_SCHEME`, `KB_URL_FETCH`.

## `/chat`

Request: free text, or a structured action produced by a UI button:

```json
{"message": "I want to consult a cardiologist", "conversation_id": null}
{"message": "", "conversation_id": "9f…", "action": {"type": "select_slot", "slot_id": 42}}
{"message": "", "conversation_id": "9f…", "action": {"type": "submit_intake", "full_name": "Kiran Shah", "phone": "9876543210", "consent": true}}
{"message": "", "conversation_id": "9f…", "action": {"type": "verify_otp", "code": "123456"}}
```

Action types: `select_doctor`, `select_slot`, `confirm_booking`, `decline_booking`, `show_appointments`,
`cancel_request`, `confirm_cancel`, `reschedule_request`, `confirm_reschedule`, `submit_intake`, `verify_otp`,
`resend_otp`, `insurance_check`, `insurance_submit_review`, `request_human`, `send_reminder`.

Response (abridged):

```json
{
  "conversation_id": "9f0c…",
  "reply": "Please review your booking: …",
  "agent": "appointment",
  "agent_trace": ["supervisor", "patient_intake", "appointment"],
  "intent": "book_appointment",
  "intent_source": "action",
  "status": "awaiting_confirmation",
  "sources": [],
  "ui": {"booking_summary": {"id": 31, "reference": "APT-7K3Q9X", "doctor_name": "Dr. Anika Rao", "start_time": "2026-12-28T09:30:00"},
         "quick_replies": ["Yes, confirm", "No, cancel"]},
  "verification": {"verified": true, "first_name": "Kiran"},
  "approval": null,
  "handoff": null,
  "emergency": false,
  "tool_calls": [{"agent": "patient_intake", "tool": "verify_phone_otp", "ok": true, "code": null},
                 {"agent": "appointment", "tool": "create_appointment_request", "ok": true, "code": null}]
}
```

`ui` keys the portal renders: `doctors`, `slots` (+`doctor`, `slot_mode`), `booking_summary`, `confirmation`,
`appointments`, `cancel_summary`, `intake_form`, `otp_form`, `insurance_form`, `insurance_result`, `approval`,
`ticket`, `notifications`, `emergency`, `quick_replies`.

## Example: curl

```bash
TOKEN=$(curl -s -X POST localhost:8000/api/v1/sessions | python -c "import sys,json;print(json.load(sys.stdin)['session_token'])")
curl -s -X POST localhost:8000/api/v1/chat -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
     -d '{"message":"What departments are available?"}'
```

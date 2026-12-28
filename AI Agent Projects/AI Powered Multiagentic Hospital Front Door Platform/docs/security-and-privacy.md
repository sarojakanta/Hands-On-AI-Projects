# Security and privacy

These controls are implemented and tested (`tests/security`, `tests/integration`). They **do not** amount to
HIPAA, ABDM or any other regulatory compliance; that would also require organisational, legal and infrastructure
measures outside this codebase.

## Progressive authentication

| Level | How | Allows |
|---|---|---|
| Public | none | FAQs, departments, hours, location, doctor search, availability, starting a booking, support tickets |
| Session | `POST /sessions` → signed session token (server-side row, 2 h TTL) | chat, own conversations, own tickets |
| Verified patient | simulated SMS OTP bound to the session (30 min) | confirming a booking, viewing / cancelling / rescheduling own appointments, insurance checks, reminders |
| Protected records | **not offered** | medical records, prescriptions and lab reports need strong authentication, which this system doesn't provide; the assistant redirects |
| Staff | e-mail + password (scrypt, lockout after 5 failures for 15 min) or OIDC token; role from DB | queues and decisions per role |

An appointment reference, phone number or patient id never unlocks data on its own. Identity always comes from the
verified server-side session.

## OTP

6 digits from `secrets`. Only `HMAC-SHA256(secret, session|patient|code)` is stored. Codes expire after 5 minutes
and allow 5 attempts, with a resend cooldown and at most 5 sends per hour per patient. A code works only in the
session that requested it. The code is never persisted: the notification record stores `******`, and chat messages
mask 6-digit numbers. `DEMO_SHOW_OTP=true` returns the code in the API response for demos; **set it to false
anywhere else**.

## Authorization

* **Patient level:** `require_patient_owns` in the service layer is used by REST and MCP paths alike. A foreign or unknown id returns the same error and is audited (`cross_patient_access_denied`).
* **Staff RBAC:** `admin`, `approver`, `support`, `insurance_desk` (`STAFF_PERMISSIONS`). Decision rights are per approval type, and the role is always read from the database, never from token claims.
* **Staff portal tailoring:** `/staff/me` returns `capabilities` computed from the same permission table. The portal hides tabs, buttons and decision forms the role cannot use; the API still enforces every request.
* **Front-desk appointments view** (`appointments:read`: admin, approver, support): patient name and masked mobile only, no e-mail and no clinical data. Every view is audited with its filters and row count, never with patient details. The portal loads the list once per session and on **Show appointments**, so ordinary page refreshes don't create audit noise.
* **Tool permissions:** a per-agent allow-list, checked by both the client and every server.
* **Approvals:** single use (atomic claim), bound to approval type, patient and original target; escalated items can be decided only by an admin.
* **Session isolation:** conversations, messages and tickets are bound to the session; other sessions get 404.

## PII and data minimisation

* Intake collects only name, mobile number and an optional e-mail. Symptoms and history are never requested.
* Insurance member ids are stored as last 4 digits plus a keyed HMAC.
* Stored chat messages, ticket text, approval summaries and audit details are masked (phones, e-mails, Aadhaar, PAN, card and member numbers, OTP-like codes).
* Prompts to external LLMs pass through Presidio (`PERSON`, `LOCATION`, contacts, IDs) plus regex rules, then `<ENTITY>` placeholders. `LLM_ALLOW_EXTERNAL=false` keeps everything local (Ollama or mock). Transactions never send patient records to an LLM.
* Logs: a redaction filter removes secrets, bearer tokens, e-mails and phone numbers; MCP servers never log arguments.

## Consent

`consent_records` stores purpose, decision and notice version. Intake requires consent for `appointment_contact`,
and insurance checks record `insurance_check`. The REST endpoint rejects intake without consent. In chat, sending
details after the displayed notice counts as consent, and the form uses an explicit checkbox.

## Guardrails

| Threat | Control |
|---|---|
| Prompt injection in user text | Normalisation (NFKC, zero-width removal) and heuristics → blocked + audited. Structural controls (tokens, allow-lists, service authorization) hold even if heuristics miss. |
| Injection via documents | Ingestion accepts only `.md`/`.txt` under the two approved folders, with `approved: true` front matter. Instruction-like content is quarantined. Retrieved text is wrapped in `<untrusted_data>`. |
| LLM routing abuse | LLM used only when rules fail; output constrained to a fixed intent list; rule-matched messages never reach it |
| Unsafe output | `validate_output`: clinical claims, dosages, secrets, JWTs, prompt leakage and unknown URLs → safe fallback |
| Medical harm | Emergency detection first; diagnosis / prescription / report interpretation declined with a referral |
| Abuse / brute force | Sliding-window rate limits (chat, auth), OTP limits, staff lockout |
| Error leakage | Uniform error envelope; unhandled errors → generic `INTERNAL_ERROR`; LLM provider errors never echo bodies |

## Knowledge-base uploads (admin)

| Risk | Control |
|---|---|
| Malicious or oversized files | Type allow-list (.md .txt .html .pdf .docx), `KB_MAX_FILE_MB` limit, text extraction only. Files are never executed or served back, and stored documents are plain Markdown. |
| Prompt injection through documents | Every document is scanned before it is written; instruction-like content is refused (`KB_PROMPT_INJECTION`). Ingestion re-checks on every rebuild. |
| Reading arbitrary server files | Folder import only resolves paths inside `KB_IMPORT_ROOTS`; symlinks and everything else are refused. |
| Server-side request forgery (SSRF) | URL import accepts http(s) only, with no credentials. Every resolved address must be public (no loopback, private, link-local or metadata ranges). Each redirect is re-checked, at most 3 are followed, and size and time are capped. A DNS answer that changes between the check and the download (DNS rebinding) is not fully excluded; set a network egress proxy in production. |
| HTML injection in the portal | Document titles and file names are HTML-escaped on the knowledge-base cards. |
| Who can change answers | Only `admin` (`knowledge:manage`). The MCP tools that write the index check the same permission inside the hospital server. |
| Accountability | `kb_document_added`, `kb_document_rejected`, `kb_document_deleted` and `kb_rebuilt` are audited, without document content. |

## Secrets

All secrets come from environment / `.env` (`pydantic` `SecretStr`, so not shown in `repr`). `.env` is git-ignored;
`.env.example` contains no values. Without `SECRET_KEY` a random per-process key is generated (tokens die on
restart). MCP subprocesses receive the key through their environment.

## Encryption-ready design

Sensitive columns are isolated (patients.phone/email, insurance hashes) for column-level encryption or a KMS-backed
TypeDecorator. In production use PostgreSQL with encryption at rest, TLS everywhere and a secrets vault.

## Audit trail

`audit_logs` records logins, OTP events, intake, consent, holds, confirmations, cancellations, reschedules,
approval requests and decisions, workflow resumption, ticket actions, notifications, tool and permission denials,
prompt-injection blocks and medical-advice refusals. Writes use their own transaction so denials are recorded even
when the request fails. Staff with `audit:read` (approver, admin) see the history in the staff portal.

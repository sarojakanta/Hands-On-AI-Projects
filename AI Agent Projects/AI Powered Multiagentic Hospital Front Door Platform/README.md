# SGen Multiagentic Hospital Front Door Platform

© 2026 Sarojakanta Pattanayak. All rights reserved.

Demonstration deployment for **Greenfield City Hospital** (synthetic).

A locally runnable hospital "digital front door": a public patient enquiry portal and a hospital staff portal backed by
a FastAPI service, a LangGraph supervisor with six specialised agents, six MCP servers, RAG over approved hospital
documents, simulated OTP verification and a human-in-the-loop approval workflow.

All patients, doctors, staff and insurers are **synthetic**. SMS/e-mail and insurer services are **mocks**.
This is an administrative assistant; it does not diagnose, prescribe or make clinical decisions.
Security controls are implemented, but **no regulatory compliance (HIPAA, ABDM, etc.) is claimed**.

```mermaid
flowchart LR
  P[Patient Portal<br/>Streamlit] --> API[FastAPI /api/v1]
  S[Staff Portal<br/>Streamlit] --> API
  API --> G[LangGraph supervisor]
  G --> A1[Patient Intake] & A2[Hospital RAG] & A3[Appointment] & A4[Insurance] & A5[Follow-up] & A6[Escalation]
  A1 & A2 & A3 & A4 & A5 & A6 --> C[MCP client<br/>capability tokens]
  C -->|stdio| M1[hospital] & M2[patient] & M3[appointment] & M4[insurance] & M5[notification] & M6[escalation]
  M1 --> R[(ChromaDB)]
  M1 & M2 & M3 & M4 & M5 & M6 --> SV[Services + repositories] --> DB[(SQLite via SQLAlchemy/Alembic)]
  G -. optional .-> L[LLM manager: Ollama / OpenAI / Claude / Groq / OpenRouter / mock]
```

## What works

| Capability | Status |
|---|---|
| Hospital FAQs, departments, hours, location (RAG with sources, "cannot verify" fallback) | Functional |
| Doctor / specialty search, slot availability | Functional (public, no login) |
| Booking: intake → simulated OTP → hold → patient confirmation → confirmed | Functional |
| Cancellation and rescheduling (verified patients only) | Functional |
| Late changes (< 24 h) → staff approval → workflow resumes | Functional |
| Insurance eligibility, missing documents, uncertain cases → insurance desk | Functional against a **mock insurer** |
| Confirmations, reminders (chat + batch job) | Functional against a **mock SMS/e-mail gateway** |
| Human handoff / complaints / emergency escalation tickets | Functional |
| Staff portal: login, queues, approve/reject/modify/escalate, tickets, audit | Functional |
| Admin knowledge base: upload files, import from a server folder or a web link, per-document chunk counts, delete, rebuild | Functional (admin only) |
| Emergency detection and guidance, no diagnosis/prescription | Functional (rule-based) |
| PII masking (Presidio + regex), audit trail, rate limiting, RBAC, tool permissions | Functional |
| OIDC staff login | Implemented verifier, **not tested against a live IdP** |
| Medical records / lab reports | Deliberately **not** exposed; the assistant explains how to get them |

## Requirements

* Python 3.11+ (developed on 3.14, Windows)
* ~2 GB disk for the embedding model and spaCy model (downloaded once)

## Setup

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1            # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
python -m spacy download en_core_web_sm
Copy-Item .env.example .env           # macOS/Linux: cp .env.example .env
```

Edit `.env`:

* `SECRET_KEY`: generate with `python -c "import secrets; print(secrets.token_urlsafe(48))"`.
* `DEMO_STAFF_PASSWORD`: password for the four synthetic staff accounts.
* `LLM_PROVIDER`: `mock` (default, offline) or one of `ollama`, `openai`, `anthropic`, `groq`, `openrouter`.

Create the database (Alembic migration + synthetic seed) and the vector index:

```powershell
python scripts/seed.py
python -m app.rag.ingestion
```

Both steps also run automatically when the API starts, so they are optional.

## Run

### Windows: one command

```powershell
start_app.bat              # starts the API (with its six MCP servers) and both portals, then opens the browser
start_app.bat nobrowser    # same, without opening a browser
stop_app.bat               # stops exactly what start_app.bat started
restart_app.bat            # stop + start in one step (also accepts nobrowser); use it after code or .env changes
```

* **URLs:** patient enquiry portal `http://127.0.0.1:<port>/enquiry`; staff portal `http://127.0.0.1:<port>/staff` with pages
  `/staff/appointments`, `/staff/approvals`, `/staff/appointment-exceptions`, `/staff/insurance`,
  `/staff/support-tickets`, `/staff/handoff-queue`, `/staff/audit-log` and `/staff/knowledge-base`. Each role only gets its own pages.
* **Ports:** the preferred ports are 8000 (API), 8501 (patient portal) and 8502 (staff portal). If another program is using one, the script moves to the next free port and prints the URLs it actually used. Set `HDF_API_PORT`, `HDF_PATIENT_PORT` or `HDF_STAFF_PORT` to change the preferred ports.
* **Safe stop:** `start_app.bat` records each process's PID, exact start time and port in `data\run\processes.txt`. `stop_app.bat` stops a recorded PID, together with its child processes (the MCP servers), only if that PID still has the same start time and this app's command line. It never stops processes based on the port alone, so other programs, or a PID Windows has since reused, are left alone.
* Running `start_app.bat` while the app is already running is refused.
* **Logs:** `data\logs\api.err.log`, `patient.err.log`, `staff.err.log` and `mcp-*.log`. The processes run hidden in the background.

### Manually

Three terminals (each with the virtual environment active):

```powershell
python -m uvicorn app.main:app --port 8000                       # API + six MCP servers (first start ~30-60 s)
streamlit run frontend/patient_app.py --server.baseUrlPath enquiry                     # http://localhost:8501/enquiry
streamlit run frontend/staff_app.py --server.port 8502 --server.baseUrlPath staff --theme.primaryColor "#4F46E5"  # http://localhost:8502/staff
```
(`*_app.py` wraps the portal script in `st.App` and adds the redirects below; `streamlit run frontend/staff_dashboard.py`
still works but without them.)
(Set `API_BASE_URL` for the portals if the API is not on `http://localhost:8000/api/v1`.)

* Swagger / OpenAPI: http://localhost:8000/docs
* Staff accounts (all use `DEMO_STAFF_PASSWORD`). The staff portal shows each role only what it can use:

  | Account | Role | Pages |
  |---|---|---|
  | `asha.verma@greenfield-hospital.example` | admin | Overview, Appointments, My approval queue, Appointment exceptions, Insurance, Support tickets, Handoff queue, Knowledge base, Audit history |
  | `dev.malhotra@…` | approver | Same as admin except Knowledge base; tickets are read-only |
  | `nisha.rao@…` | support | Overview, Appointments, My approval queue (visitor questions), Support tickets, Handoff queue |
  | `imran.sheikh@…` | insurance desk | Overview, My approval queue (insurance requests), Insurance |

  The **Appointments** page lists today's and upcoming bookings (filter by dates, doctor, department, status) with the patient's name and masked mobile number. Each view is recorded in the audit log.

### Portal navigation and page refresh

* Both portals use a left sidebar. Patient portal pages: `/enquiry/` (Assistant), `/enquiry/find-a-doctor`,
  `/enquiry/my-appointments`, `/enquiry/support`. Sample questions are under **Try asking** in the sidebar;
  clicking one (or **Book** on another page) opens the Assistant and shows the question at once.
* The staff portal uses an indigo theme with a dark sidebar; the patient portal is teal. Each page shows the SGen
  platform logo and the hospital logo (`frontend/assets`).
* **Refresh keeps you where you were.** Staff stay signed in (no password prompt) and patients keep their
  conversation. The browser only holds a random id cookie (`sgen_staff_sid` on `/staff`, `sgen_enquiry_sid` on
  `/enquiry`, `SameSite=Strict`); the API token stays in the Streamlit server's memory and is re-checked with the API
  on restore. **Sign out** (or **Start a new conversation**) deletes both. A different browser, an expired token, or
  a portal restart means signing in again.

### Addresses and redirects

| Typed address | Goes to |
|---|---|
| `http://127.0.0.1:8503/` or `/login` | `/staff/login` (the only staff sign-in page) |
| `/staff/` while signed out | `/staff/login` |
| `/staff/appointments` (or another page) while signed out | `/staff/login?next=appointments`, then back to that page after sign-in |
| `/staff/login` while signed in | `/staff/` (overview) |
| A staff page the role can't use | `/staff/` with a "not available for your role" message |
| `http://127.0.0.1:8501/` | `/enquiry/` |

Redirects are temporary (307), so browsers don't cache them when the port changes. `next=` only accepts the portal's
own page names, so it can't send anyone to another site. Signing out lands on a plain `/staff/login`.

### Right-hand "At a glance" panel

The panel stays in view while the page scrolls and has its own scrollbar when its cards don't fit. **Hide** /
**At a glance** buttons close and reopen it; the choice is kept in a display-only cookie (`sgen_staff_panel`,
`sgen_enquiry_panel`) so it survives a refresh.

* **Staff:** live counts from `GET /api/v1/staff/summary`, filtered by role (a group appears only if the role holds
  the matching read permission): my work (decisions waiting for me, tickets assigned to me), appointments today
  (booked, still to come, next time, doctors with clinics, open slots), bookings (next 7 days, held, confirmed and
  cancelled today), approvals by type, patient support (open, critical, waiting for a person, emergencies today),
  insurance reviews, today's activity (conversations, messages, sign-ins, denied actions) and, for admins, the
  knowledge base and system status (warm-up, answer cache). The summary holds counts only, no patient details.
* **Patients:** verification status, upcoming appointments and next visit (after verification), doctors with slots
  today, emergency numbers and opening hours.

### Answer speed

Answers composed by the LLM are cached (`RAG_ANSWER_CACHE_SIZE=256`, `RAG_ANSWER_CACHE_TTL_SECONDS=3600`). The key
includes the exact text of the document chunks used, so editing a document never serves an old answer. At start-up
the API loads the Ollama model and pre-answers the common questions in the background
(`RAG_WARMUP_ON_STARTUP=true`; progress in `GET /api/v1/health/ready` → `answer_warmup`). `OLLAMA_KEEP_ALIVE=30m`
and a ping every `OLLAMA_KEEP_WARM_INTERVAL_SECONDS=600` keep the model loaded. Only the top
`RAG_LLM_CONTEXT_CHUNKS=3` chunks are sent to the LLM. A new, uncached question still takes one LLM call
(about 9–10 s for `llama3.1` on CPU; a smaller model such as `llama3.2:3b` is faster).

### Knowledge base administration (admin)

Staff portal → **Administration → Knowledge base** (`/staff/knowledge-base`):

* **Summary cards:** documents, chunks indexed, FAQ and policy documents, and documents added by staff. Each document has its own card with its chunk count taken from the live search index.
* **Add documents** in three ways. Formats: Markdown, text, HTML, PDF with a text layer, and Word `.docx`, up to 10 MB each.
  1. **Upload files** from your computer (several at once).
  2. **Import from a server folder:** a file or a whole folder, but only inside `KB_IMPORT_ROOTS` (default `data/import`).
  3. **Import from a web link:** public http(s) pages or documents only. Links to localhost, private or cloud-metadata addresses are blocked, including through redirects.
* **Checks on every document:** it is scanned for prompt injection, duplicates of existing content are refused, and the result of each file is shown.
* **Storage:** documents are kept in `KB_UPLOAD_DIR` (default `data/knowledge_base`) and indexed straight away by the hospital MCP server, which owns the index.
* **Delete and rebuild:** documents added by staff can be deleted; bundled documents are read-only. **Maintenance → Rebuild index** re-embeds everything.
* **Audit:** every add, rejection, delete and rebuild is recorded, without document content.
* Staff accounts are created once, when the database is first built. Changing `DEMO_STAFF_PASSWORD` later does not
  change existing accounts; use `python scripts/set_staff_password.py <email>` (prompts) or
  `python scripts/set_staff_password.py --all --from-env`.
* Environment variables override `.env`. If a shell has `DATABASE_URL`, `SECRET_KEY` etc. set, the app started from it
  uses those values.
* Synthetic patients (one family sharing a mobile number): Ravi Kumar (has an appointment inside the 24 h window),
  Meera Iyer and Sanjay Patel, all `+919966697165` / `sarojakanta16@gmail.com`. Sign in with the name and that
  number. With `OTP_DELIVERY=demo` and `DEMO_SHOW_OTP=true` the code is shown in the portal.

## Patient e-mail and SMS

Booking confirmations, cancellations, reschedules (old and new time), automatic reminders 24 h and 2 h before each
visit, OTP codes and staff decision updates go out by SMS (Twilio) and e-mail (SMTP, Gmail by default).

1. Add to `.env` (see `.env.example`): `EMAIL_FROM`, `EMAIL_APP_PASSWORD` (a Google App Password), and
   `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM_NUMBER`. With `EMAIL_PROVIDER=auto` / `SMS_PROVIDER=auto`
   (default) the real provider is used as soon as its settings are present; otherwise messages are simulated.
2. Check and test:
   ```powershell
   python scripts/send_test_notification.py --status            # which providers are active (no secrets printed)
   python scripts/send_test_notification.py --simulate          # full local simulation, nothing real is sent
   python scripts/send_test_notification.py --email --sms       # real test e-mail + SMS to the demo contacts
   ```
   Admins can also call `GET /api/v1/admin/notifications/status` and `POST /api/v1/admin/notifications/test`.
3. Restart the app (`restart_app.bat`). For a real OTP SMS set `OTP_DELIVERY=twilio`; if the SMS fails, the code is
   shown on screen instead (with `DEMO_SHOW_OTP=true`).

How it works:
* Messages are saved first and sent by a background worker in the API (every `NOTIFICATION_WORKER_INTERVAL_SECONDS`),
  so booking never waits for e-mail or SMS. Temporary failures are retried with increasing waits (30 s, 1 min,
  2 min, ...) up to `NOTIFICATION_MAX_ATTEMPTS`; permanent ones (bad credentials, invalid or unverified number) are
  not. Unsent messages survive a restart.
* Each confirmation, cancellation, reschedule and reminder is sent once (de-duplication key per appointment and
  channel). Reminders are skipped for cancelled appointments and when the booking was made inside the window.
* Texts live in `data/notification_templates.json` with `{{placeholders}}`; edit and restart. Unknown or missing
  placeholders stop startup with a clear error. Patient values are HTML-escaped in e-mails; no medical details.
* `NOTIFY_ALLOWED_RECIPIENTS` restricts real messages to the listed contacts (demo safety net); others are recorded
  as `blocked`. Message history stores masked recipients only; the OTP code is never stored.
* Staff portal "At a glance" → Today's activity shows SMS/e-mail sent, failed and waiting.
* `python scripts/set_demo_contacts.py` sets every patient's phone/e-mail to the demo contacts (backup first).

## LLM providers

The platform works fully offline with `LLM_PROVIDER=mock`. Rules route requests and RAG answers are extractive
from approved documents. With a real provider in the default deterministic mode, the LLM is used for
(1) classifying messages that no rule matches, constrained to a fixed intent list, and (2) phrasing RAG answers
strictly from retrieved text, with output validation and an extractive fallback. In agentic mode (see below) the
LLM also routes messages and chooses each agent's tools. Transactions (booking, cancellation, approvals) never
depend on LLM output alone: code checks every proposal and the patient confirms.

The code and `.env.example` default to `mock` / `deterministic` so a fresh copy runs offline without keys.
For production with Claude, set in `.env`: `LLM_PROVIDER=anthropic`, `LLM_MODEL=` (empty),
`AGENT_MODE=agentic`, `AGENTIC_AGENTS=all`, `AGENT_TIMEOUT_SECONDS=60`.

| Provider | `LLM_PROVIDER` | Key | Default model setting |
|---|---|---|---|
| Ollama (local) | `ollama` | none (`OLLAMA_BASE_URL`) | `OLLAMA_DEFAULT_MODEL=llama3.1:8b` |
| OpenAI | `openai` | `OPENAI_API_KEY` | `OPENAI_DEFAULT_MODEL=gpt-4o-mini` |
| Anthropic Claude | `anthropic` | `ANTHROPIC_API_KEY` | `ANTHROPIC_DEFAULT_MODEL=claude-haiku-4-5-20251001` |
| Groq | `groq` | `GROQ_API_KEY` | `GROQ_DEFAULT_MODEL=qwen/qwen3.8-27b` |
| OpenRouter | `openrouter` | `OPENROUTER_API_KEY` | `OPENROUTER_DEFAULT_MODEL=openai/gpt-4o-mini` |

* `LLM_MODEL` overrides the model of the primary provider only.
* `LLM_FALLBACK_PROVIDERS=ollama,groq` tries providers in order if the primary fails.
* `LLM_MAX_INPUT_CHARS` (default 24000) trims prompts; `LLM_MAX_OUTPUT_TOKENS` (default 2048) caps completions.
* Prompts sent to cloud providers are PII-masked first; `LLM_ALLOW_EXTERNAL=false` blocks cloud providers entirely.

## Agentic mode

By default (`AGENT_MODE=deterministic`) agents follow fixed code paths. In agentic mode the LLM decides which
tools to call, with which arguments, and what to answer. Code keeps the safety rules, so a wrong or slow model
can't book, cancel, send or reveal anything it shouldn't.

```ini
AGENT_MODE=agentic
AGENTIC_AGENTS=all            # or e.g. supervisor,appointment,hospital_rag
LLM_PROVIDER=ollama           # any provider with tool calling; "mock" can't
LLM_MODEL=qwen3:8b
```

| Agent | What the model decides | What code still decides |
|---|---|---|
| `supervisor` | Which agent handles each typed message, using the conversation and the current step | Buttons, verification, numbered choices, OTP; asking for a person, complaints and ticket status always follow the rules |
| `appointment` | Doctor/slot/appointment lookups; proposes book, cancel or reschedule | The summary, the patient's explicit "yes", the 24-hour approval rule, notifications; ids must come from tool results; the cancel reason never comes from the model |
| `hospital_rag` | What to search (FAQ, policy, hours, location, departments) and with which queries | Sources only from results above `RAG_MIN_CONFIDENCE`; otherwise "can't verify" and an offer of staff |
| `insurance` | Insurer, member ID and intent from the patient's words; documents or eligibility check | The check runs only for a partner insurer and a member ID the patient typed; "eligibility only" wording; staff review |
| `followup` | Which appointment the reminder is for | Sends only for the patient's own confirmed appointment |
| `escalation`, `patient_intake` | Nothing: always deterministic | Instant human handoff; names, mobile numbers and OTP codes never go to the model |

In every agent:

* Each agent sees only its allow-listed tools; `auth_token` and `approval_id` are never model arguments, and the
  MCP server checks permissions again on every call.
* Emergency, prompt-injection and medical-advice checks run before the supervisor and don't depend on the model.
* The patient's own appointments and insurance checks need verification first.
* Any model failure, timeout, loop or unsupported answer falls back to the deterministic agent for that turn.
* The supervisor and agents share the last `AGENT_HISTORY_MESSAGES` stored messages (contacts and codes masked).
* `/api/v1/chat` returns `agent_steps` (tool names, success, timings; no prompts or arguments) for tracing.
* At startup the API logs `Agent mode: ...; agentic: ...` and warns about unknown names in `AGENTIC_AGENTS`.

**Speed:** on a CPU-only machine with `qwen3:8b`, agentic replies take about 1–4 minutes (set
`AGENT_TIMEOUT_SECONDS=300`). Cloud models answer each step in 1–3 s. This is why the default stays deterministic.

**Model choice:** tool calling needs a model that supports it. On Ollama, `qwen3:8b` chose the right tools in 19 of
20 benchmark cases; `llama3.1` in 13 of 20; `qwen2.5vl:3b` and `deepseek-r1:8b` made no tool calls.

**Cloud providers:** Anthropic and the OpenAI-compatible APIs (OpenAI, Groq, OpenRouter) are implemented and covered
by tests against simulated responses. Anthropic (`claude-haiku-4-5-20251001`) was also checked live with
`python scripts/check_agentic_provider.py anthropic`: four turns (doctor search, a follow-up using memory, hours,
insurance) all ran agentic in 2–5 s each, for under one US cent. OpenAI, Groq and OpenRouter are not yet checked
live; run the same script once per provider before using it in production. Phone numbers and e-mails are masked
before prompts leave the machine. Names, appointment details, member IDs and the patient's messages are not, so a
data processing agreement with the provider is needed.

## Tests

```powershell
python -m pytest
```

The suite uses a temporary database, the mock LLM and real MCP subprocesses. It needs no network or paid API.
It covers unit, integration (MCP + end-to-end chat), security and agent-routing evaluation. See
[docs/test-scenarios.md](docs/test-scenarios.md).

## Project layout

```text
app/
  api/v1/          REST endpoints (chat, patients, doctors, appointments, insurance, notifications, support, approvals, staff, health)
  orchestrator/    LangGraph state, supervisor, routing rules, graph, tool gateway, engine (turns + approval resumption)
  agents/          patient_intake, hospital_rag, appointment, insurance, followup, escalation
  mcp/             client.py + servers/{hospital,patient,appointment,insurance,notification,escalation}_server.py
  rag/             ingestion, embeddings, retrieval, grounded answering
  security/        authentication, authorization, consent, pii_detector, masking, audit, rate_limit
  guardrails/      input/output validation, prompt injection, medical safety, tool permissions
  services/ repositories/ models/ schemas/ database/ integrations/ (LLM providers, mock SMS, mock insurer)
frontend/          patient_portal.py, staff_dashboard.py, components/
data/              hospital_faqs/, hospital_policies/, synthetic_data/
migrations/        Alembic
tests/             unit/, integration/, security/, agent_evaluation/
docs/              architecture, agent design, MCP design, security, API, test scenarios, deployment
```

## Known limitations

* SMS/e-mail are simulated until Gmail/Twilio settings are added (see "Patient e-mail and SMS"). "sent" means the
  provider accepted a message; delivery receipts are not tracked. The insurer API is simulated (outcomes depend on
  the member ID's last digit, see `app/integrations/insurance_gateway.py`).
* SMS to Indian numbers from a non-DLT-registered sender may be filtered by carriers (TRAI DLT rules). A Twilio
  trial account only sends to numbers verified in the Twilio console.
* Family members sharing a number are told apart by name only; anyone holding the phone can verify as any of them.
* Intent rules and emergency detection are English-only and keyword-based. They are deliberately sensitive, so expect some false positives.
* Rate limiting is in-memory per process; use Redis for multiple instances.
* SQLite is single-node. The schema is managed by Alembic and portable to PostgreSQL, but this hasn't been run on PostgreSQL.
* Staff decisions are posted into the patient conversation; the patient portal fetches them with "Check for updates" (no push).
* Presidio's small spaCy model misses some names; outbound LLM masking also applies regex rules.
* The OIDC verifier is implemented but has not been tested against a real identity provider.

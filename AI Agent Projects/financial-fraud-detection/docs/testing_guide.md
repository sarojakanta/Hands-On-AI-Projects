# Testing Guide

```powershell
.\.venv\Scripts\python -m pytest                 # all tests
.\.venv\Scripts\python -m pytest tests/unit      # unit only
.\.venv\Scripts\python -m pytest -m integration  # integration only
```

## Isolation

`tests/conftest.py` points `DATA_DIR` and `DATABASE_URL` at a temporary directory for the whole
session, so tests never touch `data/fraud_platform.db`. The schema is created by running the
**Alembic migrations** (not `create_all`), so migrations are tested on every run. A small
synthetic dataset (60 customers, 30 days) is seeded once per session.

No test calls external services. LLM-dependent tests (Phase 4+) will use mock providers.

## Phase 1 coverage

| File | What it verifies |
|---|---|
| `unit/test_config_and_logging.py` | Settings from env, SQLite default path, invalid log level, secrets hidden from repr/dump, redaction of API keys, bearer tokens and passwords in log messages and extras |
| `unit/test_synthetic_generator.py` | Reproducibility, every fraud pattern present, label consistency, fraud confined to the fraud window, referential integrity, aware datetimes, no real-looking PII (example.com, 555 numbers, private/documentation IPs, masked PANs), scenario shape (ATO failed logins, new-payee timing, burst tightness, mule ring shared device and collector), CSV export, config validation |
| `integration/test_database.py` | Migration creates all tables, **no model/migration drift**, downgrade/upgrade round trip, idempotent reference data and role permissions, loader counts, reload protection and replace, UTC round trip and Decimal money, naive datetime rejection, FK and CHECK enforcement |
| `integration/test_api.py` | Health, summary and stats against the seeded data, pagination and ordering, filters, search, ground-truth fields not exposed, 404s, 422 validation without echoing input, SQL injection payload is inert, unsafe path IDs rejected, CORS allow-list |
| `integration/test_dashboard.py` | API client error mapping and unreachable API, empty filters dropped, Streamlit entry point in a **fresh interpreter** (catches `sys.path`/import problems), Overview and Transactions views render with stub data |

## Phase 2 coverage (authentication and security)

The session fixtures create one user per role (`role_users`) and authenticated clients
(`client_as("FRAUD_ANALYST")`). Tests that change passwords, roles or locks use throwaway users
from `make_user()`, so they cannot break other tests. The shared app uses a fixed test JWT key and
high rate limits; rate-limit tests build their own app with low limits.

| File | What it verifies |
|---|---|
| `unit/test_passwords_and_tokens.py` | Argon2id hashing, salting, garbage hashes, password policy rules (without echoing the password); JWT round trip, unique `jti`, expired, wrong key, **tampered payload (role escalation)**, wrong aud/iss/typ, `alg=none`, non-allow-listed algorithm, missing claims, garbage tokens, key length per algorithm; refresh tokens random and stored hashed |
| `unit/test_rate_limit_and_permissions.py` | Sliding window, retry-after, independent keys, bounded memory; RBAC catalogue invariants (admin-only permissions, READ_ONLY has no write permissions, investigator scope); audit detail sanitisation |
| `integration/test_policy_engine.py` | Default deny, principal required, agent inherits the user's permissions, agents can PREPARE but never EXECUTE, agent allow-lists, approval must be APPROVED for the same action and target, **execute-once** plus a simulated race, denied calls never run the tool, every decision audited |
| `integration/test_auth_api.py` | Login and `/me`, case-insensitive usernames, identical responses for unknown user and wrong password, **lockout and expiry**, counter reset, inactive users, missing/expired/forged/`alg=none` tokens, roles in the token not trusted, rejections audited without the token, **refresh rotation and reuse detection**, hashed storage, logout revocation, password change ends every session, login and global **rate limits**, **no passwords or tokens in logs, audit or responses**, security headers, docs disabled in production, production key requirement |
| `integration/test_rbac.py` | **Permission matrix** (every endpoint × every role, plus unauthenticated), auth before validation, denials audited, **escalation attempts** (non-admins creating users or granting themselves roles, unknown fields, invalid roles), role change applies immediately and revokes tokens, user CRUD validation and conflicts, self-lockout and last-admin guards, unlock, reset and revoke |
| `integration/test_dashboard.py` | Bearer attached, refresh-once-then-retry, session expiry, the shared client holds no credentials, friendly login errors, **sign-in flow on the real entry point in a fresh interpreter** (ADMIN and READ_ONLY), navigation per role |

## Phase 3 coverage (fraud detection)

`tests/integration/test_risk.py` trains a model on the seeded test data once per session
(`trained` fixture) and re-scores everything; the other risk tests build on that.

| File | What it verifies |
|---|---|
| `unit/test_features.py` | Feature list matches the vector; **no label fields reach the engine**; cold-start neutral values; amount statistics; **future events never change past features**; velocity and merchant windows; tie ordering by id; impossible travel and new country; online transactions don't create travel speed; payee age, first payment, foreign and internal payees; pass-through window; shared devices across customers; failed-login window bounds; new device only for digital channels |
| `unit/test_rules_and_scoring.py` | Every rule fires alone on a crafted case and nothing fires on a neutral one; history requirements; overrides (disable, points, params); score cap; invalid configs rejected (threshold order, weights, unknown rules and params, extra fields); category boundaries; rules-only scoring; **factor points add up to the score**; negative SHAP is not a risk factor; **rules floor**; bounds and determinism; **`ml/` imports no LLM library** |
| `unit/test_model.py` | Grouped holdout metrics; holdout customers disjoint from training; separation on training data; TreeSHAP contributions reproduce the probability; shape checks; both classes required; save/load round trip; **tampered, missing or out-of-root artefacts refused**; feature-set change refused |
| `integration/test_risk.py` | **Batch and single-path features identical** (all fraud cases plus 120 random); every transaction scored, at most one alert each; **quality gate** (in-sample recall ≥ 0.8 and precision ≥ 0.7 on synthetic data); re-scoring keeps analyst decisions and never duplicates; tampered model falls back to rules; registry hashes and a single active model; alert list order and filters; detail explanation sums to the score and hides labels; triage state machine, comment rule, final status, audit; triage RBAC and no score tampering; risk explanation; behaviour profile; risk summary versus the DB; **ingestion end to end** (normal, then impossible travel, alert and FLAGGED status, no labels stored); 13 ingestion validation cases including mass assignment and injection; blocked card and payee; ingestion RBAC; **config versioning** with validation, restore and audit; model endpoints RBAC; admin re-score; **default-config creation race and concurrent config update conflict** |
| `integration/test_rbac.py` | Permission matrix extended with alerts, risk summary, risk config, rules, models, behaviour and risk explanation |
| `integration/test_dashboard.py` | Overview risk KPIs from stub data; navigation per role includes Fraud Alerts for ADMIN and FRAUD_ANALYST |

## Phase 4 coverage (LLM integration)

**No automated test calls a real model.** `tests/conftest.py` sets the default scope to the mock
provider and replaces the app's provider HTTP transport with `fake_llm_transport`. That transport
answers in Ollama and OpenAI formats, records what it received (`LLM_REQUESTS`) and refuses
everything else.

| File | What it verifies |
|---|---|
| `unit/test_llm_safety.py` | PII masking and restoring (email, phone, account, card, IP, IBAN, names; stable placeholders; no double masking); injection patterns, with no false positive on policy text; untrusted wrapper cannot be closed by the data and uses fresh tags; output redaction leaves ordinary words alone; **env-var name allow-list** (`JWT_SECRET_KEY` and others rejected); resolver reads env then `.env` and sees new keys without restart; **base-URL rules** (https, metadata IPs, credentials, query strings, LAN Ollama) |
| `unit/test_llm_providers.py` | Request shape and usage mapping for OpenAI-compatible, Ollama (native schema, `think: false`) and Anthropic; structured-output modes; **every HTTP status mapped to the right error, with the key never in messages**; network errors; missing key fails before any request; keyless local servers; model listing; mock schema-valid JSON; JSON extraction; **reasoning-block stripping** |
| `unit/test_llm_manager.py` | Retries with growing backoff then fallback; auth not retried; skip reasons (disabled, unknown, missing key); summary and logs when all targets fail; mock refused in production; input limit before any call; output-token caps; deadline; **circuit breaker** open, skip and half-open; **config change applies on the next call**; per-agent scope and inheritance; **PII masked for remote and restored, not masked for local**; echoed secret redacted; injection flags; structured validation; **one repair turn, then fallback** |
| `integration/test_llm_api.py` | Admin-only RBAC; seeded providers and credential status; provider validation (http remote, metadata IP, `JWT_SECRET_KEY`, masking off, raw `api_key` rejected); custom OpenAI-compatible provider create, duplicate and delete; in-use and built-in delete protection; scope validation; **settings apply without restart** (mock, then Ollama, then disabled with fallback); per-agent scope; **fallback when the primary is down**; cloud provider with a key gets `Bearer` auth and masked PII; enabled-but-keyless skipped with a clear message; connection test and model listing; **call logs and audit hold no prompt text**; config audit; injection flags; playground limits; **secrets never in logs, audit or the database**; seeding upgrades the Phase 1 placeholder but never overwrites admin edits; LangChain adapter routes through the manager |
| `integration/test_llm_live.py` | **Opt-in** (`RUN_LIVE_LLM=1`): real Ollama text, structured assessment and model listing. Passed with `llama3.1:latest` and `qwen3:8b` |

## Phase 5 coverage (RAG)

Tests use the deterministic `hash` embedder (`RAG_EMBEDDING_PROVIDER=hash`) and a test Chroma
directory under the session's temporary `DATA_DIR`. The fake Ollama transport returns a structured
answer that deliberately cites a source it was not given (`S9`) and states "30 minutes", so the
validation checks can be tested.

| File | What it verifies |
|---|---|
| `unit/test_rag_documents.py` | PDF pages, DOCX headings/paragraphs/tables, Markdown sections, UTF-16 and cp1252 text; **rejects** exe, missing extension, fake PDF, fake DOCX, binary text, empty and oversize files, non-Word zips, **macro documents, zip bombs, encrypted PDFs**, scanned PDFs; path-safe filenames; chunk size, overlap, page and heading; hash embedder; Ollama embedder batching, normalisation and errors; **figures check** and unit wording |
| `unit/test_llm_safety.py` (added) | **No sample policy is flagged as injection**; real approval-bypass phrases still are |
| `integration/test_knowledge.py` | **Drafts not searchable until approved**; citations with page and heading; **new version serves only after approval, old one archived**; reject rules and chunk removal; duplicate, invalid and bad-category uploads; client filename ignored for storage; **role-restricted documents hidden**; role change applies to the next search; **forged vector metadata caught by the database check**; withdraw and delete; management and read RBAC; service-level permission re-check; **injected document flagged, approval needs a comment, text wrapped in untrusted blocks in the prompt**; unknown citation and **misquoted-figure warnings**; no LLM call without sources; 503 when the LLM is down; mock flagged; status and **re-index after a model change**; audit holds no query text; sample seeding is idempotent and keeps roles |
| `integration/test_llm_live.py` (added) | Opt-in: real Ollama `qwen3-embedding` ranks related text above unrelated |

## Phase 6 coverage (multi-agent)

Agent tests use the mock LLM, so a full nine-agent run takes seconds. `trained` (shared fixture in
`tests/conftest.py`) trains the model once; `policies` approves three policy documents.
`tests/conftest.py` pins `LLM_TIMEOUT_OVERRIDE_SECONDS=0`, `LLM_DEADLINE_OVERRIDE_SECONDS=0` and
`INVESTIGATION_DEADLINE_SECONDS=1800`, so a developer's `.env` overrides do not change test behaviour.

| File | What it verifies |
|---|---|
| `integration/test_agents.py` | **Full workflow through the API** (202, background run, every agent recorded, compliance triggered, mock flagged, evidence types, document-version links, PENDING approval on the right target, alert moved to UNDER_INVESTIGATION); fraud_risk equals the engine score; **re-run does not duplicate evidence or approvals**; RBAC and assigned-only access (404); input validation; **failing agent retried then degraded**; deadline and step limits; 429 when slots are full; **injected description cannot redirect an action target**; nothing proposed below HIGH; notes and assignment audited; **`investigate` CLI** runs synchronously and refuses users without `investigations:run` |
| `unit/test_agent_prompts.py` | Worst-case prompt **fits the 4096-token Ollama context** with repair headroom; compact JSON; placeholder templates; **template copies detected**; comparison signs not mistaken for placeholders; **block tags cited by the model mapped back to `S<n>`** |
| `unit/test_agent_scenarios.py` | Rule-based scenario hints (account takeover and money mule cases from the live runs); known "missing" items removed; **compliance concerns need a valid source and a known, unsatisfied fact**; **escalation required for suspected mules when a policy says so**; tag citations ignored; repeated summaries detected |
| `unit/test_llm_manager.py` (added) | **Slow primary leaves time for the fallback**; **prompt larger than the context window refused, not truncated**; call logs use the requested scope name |
| `unit/test_llm_providers.py` (added) | Ollama sends `num_ctx` only when a context window is configured |
| `integration/test_llm_api.py` (added) | `.env` timeout overrides apply at runtime without changing the database |
| `integration/test_dashboard.py` (added) | Investigations page shows progress, AI vs rule-based scenario warning, approvals and agent rows; no re-run while running; navigation per role |

## Phase 7 coverage (knowledge graph)

| File | What it verifies |
|---|---|
| `unit/test_graph.py` | Hand-made data: **mule ring found** with members, payers, collector, pass-through and score; **household, biller and public-IP hub are not rings**; ring by collector pass-through without a shared device; **money paths follow time order** (a month-old payment is not chained) and rank by amount; money sources before an outgoing payment; `as_of` hides later links; neighbourhood cap and hubs not expanded; **loader SQL never selects fraud labels, mule flags or names**; DOT labels escaped |
| `integration/test_graph_api.py` | RBAC (401, 403 for READ_ONLY and INVESTIGATOR); stats match the database; **ring members equal the synthetic mules that acted** (labels used for evaluation only); ring, customer and transaction views; 404/422; **graph cached, rebuilt after a data change, and back after rollback** |
| `integration/test_agents.py` (added) | Knowledge Graph agent on a mule alert: `mule_ring` finding, networkx provider, display subgraph only in evidence, `graph:ring` drives the MONEY_MULE hint |
| `integration/test_dashboard.py` (added) | Network Analysis page lists rings and draws the selected one; navigation per role |

## Phase 8 coverage (human in the loop)

`policies` (approved test documents) moved to `tests/conftest.py` so several modules share one upload.
The approval tests create their own alerts on transactions without one (`own_alert`), so they do not
compete with the agent tests for the few seeded CRITICAL alerts.

| File | What it verifies |
|---|---|
| `integration/test_approvals.py` | **Four-eyes**: the requester gets 403 and the queue says why; another user approves and the **simulated freeze runs once** (second decision and re-execute: 409); investigation back to IN_PROGRESS; audit order and case history. Reject, duplicate request 409, re-request after rejection; comment and field validation; **targets from case data** (no payee: 400; close via actions: 422); RBAC (READ_ONLY, INVESTIGATOR, audit ADMIN-only, investigators only on assigned cases); **closure** blocked while actions are open, one close request at a time, self-approval refused, then CLOSED with outcome and alert status, no re-run or new requests; **failed execution stays APPROVED** with the error and succeeds on retry; four-eyes can be switched off; audit filters |
| `integration/test_agents.py` (added) | Agent proposals record the run starter as requester and audit `APPROVAL_REQUESTED` as AGENT |
| `integration/test_dashboard.py` (added) | Approval Queue shows the four-eyes reason instead of buttons; Audit Log and Risk Settings render; risk payload keeps only real overrides and passes `RiskConfig` validation; navigation per role |

## Phase 9 coverage (hardening)

| File | What it verifies |
|---|---|
| `integration/test_hardening.py` | **Route inventory**: every OpenAPI operation returns 401 without a token (except the 4 public routes) and gives READ_ONLY no data outside its dashboard endpoints and never a 5xx; security headers on success and error responses, none of CSP on `/docs`, `X-Request-ID` truncated; **413 before parsing**, larger upload limit honoured; **X-Forwarded-For only from trusted proxies** (spoofing does not reset the limit; audit records the real client); **database rate limit shared by two app instances**; **startup marks interrupted runs FAILED** and deletes old tokens; readiness checks without URLs; **4 concurrent writers × 25 commits without `database is locked`**; `backup-db` copy is consistent and `--keep` never deletes manual copies; `cleanup-tokens` |
| `integration/test_e2e.py` | One case through every phase: ingest two transactions (impossible travel) → alert with factors → 9 agents with RAG and graph evidence → four-eyes refusal → approved freeze executed (transaction FROZEN) → closure approved by a second person → alert CONFIRMED_FRAUD → ordered case history and audit rows |
| `unit/test_hardening.py` | Client-IP resolution cases (CIDR, right-most untrusted hop, garbage); headers; body limit by length and by stream; unsafe settings refused (wildcard CORS; production: four-eyes off, LLM overrides, plain logs); **database limiter shared between instances**, refused hits counted, windows expire; **search does not consult the approximate index for small readable sets** and filters still apply above the threshold |

The Phase 9 run of the full suite exposed two bugs, both fixed and covered: the login limiter used
the global instead of the app's trusted-proxy settings, and a large draft upload made Chroma's
filtered search return nothing.

Live Ollama runs are measured with real data copies, not in the automated suite; results are in
[agent_workflows.md](agent_workflows.md#6-performance-on-a-laptop-cpu-measured).

## Known warning

`StarletteDeprecationWarning: Using httpx with starlette.testclient is deprecated` comes from the
installed Starlette version's `TestClient` and does not affect results.

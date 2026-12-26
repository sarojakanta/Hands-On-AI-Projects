# Security Architecture

## Layers

```mermaid
flowchart TB
    R[Request] --> RL[API rate limit middleware]
    RL --> AU[get_principal: JWT + DB checks]
    AU --> RB["require(permission): RBAC"]
    RB --> SV[Service layer: business rules]
    SV --> PE[Policy Enforcement Engine: agent tools / sensitive actions]
    PE --> AQ[Approval request check + atomic claim]
    SV --> AD[(Audit log)]
    PE --> AD
    AU -. denial .-> AD
    RB -. denial .-> AD
```

## Policy Enforcement Engine (`security/policy_engine.py`)

Every sensitive tool call, from an agent or from a human through a service, goes through
`PolicyEnforcementEngine.invoke(request, session, func, ...)`.

| Rule | Behaviour |
|---|---|
| Default deny | Tools not in the registry are rejected |
| Principal required | Agents always act for an authenticated human; their access is that human's permissions |
| Agents never EXECUTE | Any EXECUTE-level tool called with `agent_name` set is denied, even with an approval |
| Agent allow-list | A tool may be restricted to named agents |
| Permission | The principal must hold the tool's `required_permission` |
| Approval | EXECUTE tools need an `ApprovalRequest` that is APPROVED, for the same action type and the same target |
| No double execution | Before running, the engine atomically updates `APPROVED → EXECUTED WHERE executed_at IS NULL`; only one caller can succeed |
| Audit | Every decision (ALLOWED or DENIED) and every non-READ execution is written to `audit_logs` |

### Permission levels and the tool catalogue

| Level | Tools (implementations arrive in Phases 6 and 8) |
|---|---|
| READ | `transactions.read`, `customer_profile.read`, `knowledge.search`, `graph.query` |
| PREPARE | `report.prepare`, `action.propose` (creates a PENDING approval request) |
| EXECUTE (humans only, approval required, simulated) | `account.block`, `transaction.freeze`, `beneficiary.block`, `card.block`, `investigation.close` |

No tool connects to a real banking system. EXECUTE actions are simulations.

## Application security controls

| Control | Implementation | Verified by |
|---|---|---|
| Authentication | OAuth2 password flow, JWT, DB-backed checks | `test_auth_api.py` |
| RBAC | `require()` on every protected route; permissions from the DB per request | `test_rbac.py` permission matrix |
| Role escalation | Admin-only user management, unknown fields rejected (`extra="forbid"`), self-demotion and last-admin guards, roles in the JWT ignored | `test_rbac.py`, `test_auth_api.py` |
| Rate limiting | Login/refresh per IP plus a global per-IP API limit | `test_auth_api.py` |
| Lockout | Consecutive failures lock the account; admins can unlock | `test_auth_api.py`, `test_rbac.py` |
| Input validation | Pydantic schemas, path patterns, length limits; 422 responses never echo input | `test_api.py`, `test_rbac.py` |
| SQL injection | SQLAlchemy expressions with bound parameters only | `test_api.py` |
| Secrets | `SecretStr`; minimum key length per algorithm; production refuses an empty key; secrets only from env/`.env` | `test_config_and_logging.py`, `test_passwords_and_tokens.py` |
| Log and audit hygiene | Redaction filter on logs; `sanitize_details` on audit; query strings not logged | `test_passwords_never_reach_logs_audit_or_responses` |
| Response headers | `nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store` on API responses | `test_security_headers_present` |
| CORS | Explicit allow-list (`CORS_ORIGINS`) | `test_cors_allows_only_configured_origin` |
| Production hardening | `/docs` and `/openapi.json` disabled; `DEBUG` forbidden; JWT key required | `test_docs_disabled_in_production` |
| Model artefact integrity | Pickle-based files load only after their SHA-256 matches the registry, and only from inside `data/models/`; on failure, rules-only scoring | `test_model.py`, `test_tampered_model_falls_back_to_rules` |
| Mass assignment | Ingestion and alert schemas use `extra="forbid"`, so clients cannot set `is_fraud_label`, `risk_score` or similar | `test_ingest_validation`, `test_triage_permissions_and_validation` |
| Cross-customer references | Ingestion checks that the account, card and payee belong to the customer, with generic messages | `test_ingest_validation` |
| Scoring independence | Fraud scores come from rules and ML only; a test fails if `ml/` imports any LLM library | `test_scoring_code_does_not_use_llms` |
| LLM credential isolation | Keys stay in env or `.env`; the database stores only the variable name, restricted to `*_API_KEY` / `*_API_TOKEN`; responses show `credential_status` only | `test_llm_safety.py`, `test_secrets_never_reach_logs` |
| PII to external LLMs | Mandatory, reversible masking for every non-local provider | `test_pii_masked_for_remote_and_restored_in_answer`, `test_cloud_provider_with_key_masks_pii` |
| SSRF through provider URLs | https for remote hosts, link-local and metadata IPs blocked, no URL credentials or redirects | `test_unsafe_base_urls_rejected`, `test_provider_validation` |
| LLM limits | Input/output caps, per-call deadline, bounded retries, circuit breaker | `test_llm_manager.py` |
| Prompt injection | Untrusted-data wrapping with random tags, scan flags, output redaction | `test_llm_safety.py`, `test_injection_flags_reported_by_playground` |
| LLM call logging | Metadata only; prompts and responses never stored | `test_call_logs_hold_metadata_only` |
| Knowledge access control | Role flags filter in Chroma before ranking, every hit re-checked against the database, service re-checks `knowledge:read` | `test_role_restricted_document_is_hidden`, `test_vector_metadata_tampering_is_caught_by_database_check` |
| Malicious uploads | Content-type checks, size limits, zip-bomb, macro and encrypted-PDF refusal, generated storage paths | `test_rag_documents.py`, `test_stored_path_ignores_client_filename` |
| Poisoned documents | Injection scan at upload; approval requires a review comment; untrusted-block wrapping in prompts | `test_injected_document_is_flagged_needs_comment_and_is_wrapped` |
| Unsupported answers | Unknown-citation and figure checks add warnings; no LLM call without sources | `test_ask_validates_citations`, `test_ask_warns_when_answer_misquotes_a_figure` |

## Audit events

`LOGIN_SUCCESS`, `LOGIN_FAILED`, `LOGIN_LOCKED`, `LOGIN_RATE_LIMITED`, `ACCOUNT_LOCKED`, `LOGOUT`,
`TOKEN_REFRESHED`, `TOKEN_REFRESH_FAILED`, `TOKEN_REUSE_DETECTED`, `TOKEN_REJECTED`, `ACCESS_DENIED`,
`PASSWORD_CHANGED`, `PASSWORD_RESET`, `USER_CREATED`, `USER_UPDATED`, `USER_UNLOCKED`,
`SESSIONS_REVOKED`, `POLICY_DECISION`, `TOOL_EXECUTED`, `TRANSACTION_INGESTED`, `TRANSACTIONS_RESCORED`,
`ALERT_STATUS_CHANGED`, `RISK_CONFIG_UPDATED`, `MODEL_TRAINED`, `LLM_CONFIG_UPDATED`, `LLM_PLAYGROUND_USED`,
`KNOWLEDGE_UPLOADED`, `KNOWLEDGE_APPROVED`, `KNOWLEDGE_REJECTED`, `KNOWLEDGE_UPDATED`, `KNOWLEDGE_DELETED`,
`KNOWLEDGE_SEARCHED` and `KNOWLEDGE_ASKED` (query lengths and result IDs only, never the query text),
`INVESTIGATION_STARTED`, `INVESTIGATION_COMPLETED`, `INVESTIGATION_NOTE_ADDED`, `INVESTIGATION_ASSIGNED`,
`INVESTIGATION_CLOSED`, `APPROVAL_REQUESTED`, `APPROVAL_DECIDED`, `ACTION_EXECUTED` and `ACTION_EXECUTION_FAILED`.

Two write modes:

- `AuditService(session)` writes in the business transaction, so the audit row and the change
  commit together.
- `record_independent(...)` writes in its own transaction. It is used for 401 and 403 denials,
  which must persist even though the request's transaction is rolled back.

Failed-login bookkeeping (counter, lock, audit) is committed explicitly before the 401 is raised.

## Agent security (Phase 6)

- Every agent tool call goes through the Policy Enforcement Engine **as the user who started the
  run** and is audited (`POLICY_DECISION`, actor type `AGENT`). Denials are not retried.
- Agents hold READ and PREPARE tools only. Proposed actions are `PENDING` approval requests; their
  targets come from case fields, never from LLM text, and an idempotency key
  (`sha256(investigation:action:target)`) prevents duplicates on re-runs. Nothing is proposed below HIGH risk.
- Investigators (`investigations:read_assigned`) see only cases assigned to them; other ids return 404.
- Limits: attempts per agent, LangGraph step limit, run deadline, concurrent-run slots (429).
- LLM output is schema-validated; template copies, unsupported figures, invalid citations,
  unverified compliance concerns and scenario disagreements produce warnings shown in the report.
  Untrusted text (transaction descriptions, documents, earlier summaries) stays in random-tag blocks.

## Knowledge graph (Phase 7)

- Built from explicit column lists; fraud labels, the synthetic mule flag and customer names are never
  loaded (tested), so ring detection cannot "cheat" and graph output holds ids only.
- Same permission as banking data (`transactions:read`); agents reach it through the audited
  `graph.query` tool as the starting user.
- Path parameters are pattern-checked; DOT labels are escaped before rendering in the dashboard.
- Display subgraphs are capped (120 nodes, 60 in agent evidence) to bound response size.

## Human approval (Phase 8)

- EXECUTE tools (`transaction.freeze`, `card.block`, `beneficiary.block`, `account.block`,
  `investigation.close`) run only for a human with `approvals:decide`, against an APPROVED request
  for the same action and target, and claim it atomically (`APPROVED → EXECUTED`).
- **Four-eyes** (`APPROVAL_FOUR_EYES`, on by default): whoever requested an action, or started the
  agent run that proposed it, cannot decide or execute it (403).
- Decisions need a comment and are atomic (`PENDING` check; a concurrent second decision gets 409).
- Targets come from case fields, never from free text; effects are simulated status changes.
- The audit log is readable only with `audit:read` (ADMIN). An investigation's history is visible to
  whoever may read that case.
- Details in [approval_workflow.md](approval_workflow.md).

## Hardening (Phase 9)

| Control | Detail |
|---|---|
| Route inventory test | Every operation in the OpenAPI schema is called without a token (must be 401 unless it is one of the 4 public routes) and as READ_ONLY (no data outside its 4 dashboard endpoints, never a 5xx). A new endpoint without a permission check fails the suite |
| Request body limit | 413 above `MAX_REQUEST_BODY_KB` (1 MB), checked before anything parses the body, also for bodies sent without a length; uploads use `RAG_MAX_UPLOAD_MB` |
| Response headers | `Content-Security-Policy: default-src 'none'; frame-ancestors 'none'`, `Cache-Control: no-store`, `X-Frame-Options: DENY`, `nosniff`, `Referrer-Policy: no-referrer`, `Permissions-Policy`; HSTS in production. Swagger UI (development only) is exempt from the CSP. `X-Request-ID` is truncated to 64 characters |
| Client IP behind a proxy | `X-Forwarded-For` is used only when the direct peer is in `TRUSTED_PROXIES` (IPs or CIDRs), taking the right-most untrusted hop; otherwise spoofing the header changes nothing (tested). Used for rate limits and audit |
| Shared login limits | `RATE_LIMIT_STORE=database`: login and refresh limits are counted with one atomic upsert per attempt in `rate_limit_counters`, shared by all API processes (tested with two app instances). Refused attempts count too |
| Token cleanup | At every start and via `cleanup-tokens`: refresh tokens expired more than `TOKEN_RETENTION_DAYS` ago (rotated tokens stay until then so reuse is still detected), and denylisted access tokens past their expiry |
| Startup validation | `CORS_ORIGINS="*"` refused always. Production also refuses: short JWT secret, `DEBUG`, four-eyes off, development LLM timeout overrides, non-JSON logs |
| Interrupted runs | Runs left RUNNING by a stopped process are marked FAILED at start (`INVESTIGATION_RUN_INTERRUPTED`), so they can be re-run or closed |
| Search robustness | Exact ranking of readable chunks (see [rag_architecture.md](rag_architecture.md)); filters were never bypassed |

### Accepted dependency advisories

`pip-audit` (25 Dec 2026) reported 14 advisories in 3 packages; each is at its newest release, with
no fixed version available:

| Package | Advisories | Why it is not reachable here |
|---|---|---|
| chromadb 1.5.9 | Code injection via `trust_remote_code` on the Chroma HTTP server's collection endpoints; tenant checks in `SimpleRBACAuthorizationProvider` | The platform uses the embedded `PersistentClient`; no Chroma server runs, no Chroma embedding functions are used (vectors come from our embedder) |
| orjson 3.13.0 (via chromadb) | Buffer overflows in `dumps` of crafted lists; key-hash collisions and released memoryviews in `loads` | The API uses the standard `json` module. Data passed to Chroma is chunk text and metadata from documents an admin uploaded and another step approved |
| pillow 13.0.0 (via streamlit) | Divide overflow in `ImageMath` on crafted mode-I TIFFs | The project never calls `ImageMath` and accepts no images |

`torch` (CPU wheel from the PyTorch index) cannot be audited by pip-audit. Re-run
`python -m pip_audit` before each release.

## Remaining limits

- One API process is assumed for agent runs (in-process threads, run slots, graph cache).
- No MFA, no password-reset by e-mail, no field-level encryption at rest (synthetic data only).
- The general API rate limit stays per process even with the database store.

# API Documentation

Interactive OpenAPI docs: `http://127.0.0.1:8000/docs` while the API runs. They are disabled
when `ENVIRONMENT=production`. Use **Authorize** in the docs page to sign in with the password flow.

All `/api/v1` routes except `/auth/token` and `/auth/refresh` require
`Authorization: Bearer <access_token>`; a test checks this for every route in the schema. The
permission each route needs is listed below. See [authentication.md](authentication.md) for the token lifecycle.

General limits: request bodies above 1 MB get **413** (document uploads: 20 MB); 600 requests per
minute per client IP, 10 login or refresh attempts per minute (**429** with `Retry-After`). Responses
carry `Cache-Control: no-store`, a restrictive CSP and `X-Request-ID`.

## Health

| Method | Path | Auth | Description |
|---|---|---|---|
| GET | `/health` | none | Liveness: app, version, environment, database. 503 if the database is down |
| GET | `/health/ready` | none | Readiness: `checks` for database, schema, data, fraud_model, knowledge, llm (`ok`, `warn: ...`, `fail: ...`). 503 only if the database or schema is unusable |

## Authentication

| Method | Path | Auth | Description |
|---|---|---|---|
| POST | `/api/v1/auth/token` | none | Form fields `username`, `password`. Returns `access_token`, `refresh_token`, `expires_in` |
| POST | `/api/v1/auth/refresh` | none | `{"refresh_token": "..."}`. Rotates the token; reusing an old one revokes the session |
| POST | `/api/v1/auth/logout` | bearer | Optional `{"refresh_token": "..."}`. 204 |
| GET | `/api/v1/auth/me` | bearer | Id, username, roles, permissions |
| POST | `/api/v1/auth/change-password` | bearer | `{"current_password", "new_password"}`. 204; all sessions end |

```powershell
$t = Invoke-RestMethod -Method Post http://127.0.0.1:8000/api/v1/auth/token -Body @{username="analyst"; password="..."}
Invoke-RestMethod http://127.0.0.1:8000/api/v1/data/summary -Headers @{Authorization="Bearer $($t.access_token)"}
```

## Banking data (read-only)

| Method | Path | Permission | Description |
|---|---|---|---|
| GET | `/health` | public | App and database status; 503 if the DB is unreachable |
| GET | `/api/v1/data/summary` | dashboard:read | Row counts and labelled fraud counts per pattern |
| GET | `/api/v1/data/transaction-stats` | dashboard:read | Daily volume and per-type breakdown |
| GET | `/api/v1/customers?limit&offset` | transactions:read | Paginated customers |
| GET | `/api/v1/customers/{id}` | transactions:read | One customer |
| GET | `/api/v1/customers/{id}/accounts` | transactions:read | Accounts of a customer |
| GET | `/api/v1/transactions` | transactions:read | Filtered, paginated, newest first |
| GET | `/api/v1/transactions/{id}` | transactions:read | One transaction |

Transaction filters: `customer_id`, `account_id`, `transaction_type`, `status`, `risk_category`,
`min_amount`, `max_amount`, `search` (transaction, customer or account ID, or city; max 64 chars),
`limit` (1-500, default 50), `offset` (≥ 0).

## Fraud detection

See [fraud_detection.md](fraud_detection.md) for how scores are computed.

| Method | Path | Permission | Description |
|---|---|---|---|
| POST | `/api/v1/transactions` | transactions:ingest (ADMIN) | Simulated ingestion: validate, store, score; returns the assessment and `alert_id`. 201 |
| GET | `/api/v1/transactions/{id}/risk` | alerts:read | Assessment with the active model and config: `score`, `category`, `rule_score`, `ml_score`, `anomaly_score`, `factors`, `basis`, `stored_score` |
| GET | `/api/v1/customers/{id}/behaviour` | transactions:read | Behaviour profile: amounts by type, hours, places, devices, logins, recent versus baseline activity |
| GET | `/api/v1/alerts?status&category&min_score&customer_id&limit&offset` | alerts:read | Alerts, highest score first |
| GET | `/api/v1/alerts/{id}` | alerts:read | Alert with factors, transaction and status history |
| PATCH | `/api/v1/alerts/{id}` | alerts:triage (ADMIN, FRAUD_ANALYST) | `{"status", "comment"}`. A comment is required to dismiss or confirm; CONFIRMED_FRAUD is final |
| GET | `/api/v1/data/risk-summary` | dashboard:read | Counts by risk category and alert status; active model and config version |
| GET | `/api/v1/risk/rules` | alerts:read | Rules with default and effective points and parameters |
| GET | `/api/v1/risk/config` · `/risk/config/history` | alerts:read | Active configuration and its versions |
| PUT | `/api/v1/risk/config` | rules:manage (ADMIN) | `{"config": {...}, "comment"}` creates a new version. 422 if invalid, 409 on a concurrent update |
| GET | `/api/v1/risk/models` | alerts:read | Trained models with evaluation metrics |
| POST | `/api/v1/risk/models/train` | ml:manage (ADMIN) | Train and activate a model (synchronous, about 20 s) |
| POST | `/api/v1/risk/rescore` | ml:manage (ADMIN) | Re-score every transaction |

Example ingestion body:

```json
{"customer_id": "CUST-000001", "account_id": "ACC-000001-1", "card_id": "CARD-000001-D",
 "merchant_id": "MER-00001", "transaction_type": "CARD_PURCHASE", "channel": "POS",
 "amount": "35.20", "currency": "USD", "occurred_at": "2026-12-24T10:00:00+00:00",
 "country": "US", "city": "New York", "latitude": 40.7, "longitude": -74.0}
```

## Knowledge base

See [rag_architecture.md](rag_architecture.md). Search and answers return only approved,
current versions that the caller's roles may read.

| Method | Path | Permission | Description |
|---|---|---|---|
| GET | `/api/v1/knowledge/status` | knowledge:read | Embedding model, collection, chunk count, versions by status, versions needing re-index |
| POST | `/api/v1/knowledge/search` | knowledge:read | `{"query", "categories"?, "top_k"?}`: citations `S1..` with title, version, page, heading, score, text, injection flags |
| POST | `/api/v1/knowledge/ask` | knowledge:read | `{"question", "categories"?, "top_k"?}`: `answer`, `insufficient_context`, `citations`, `provider`, `model`, `is_mock`, `warnings`. 503 if the LLM is unavailable |
| GET | `/api/v1/knowledge/documents` | knowledge:manage | All documents with versions |
| POST | `/api/v1/knowledge/documents` | knowledge:manage | Multipart: `file`, `title`, `category`, `description`?, `allowed_roles`? (repeatable). Creates DRAFT v1. 201 |
| GET · PATCH · DELETE | `/api/v1/knowledge/documents/{id}` | knowledge:manage | Read; update `title`, `category`, `description`, `allowed_roles` (applies to the next search); delete document, chunks and files |
| POST | `/api/v1/knowledge/documents/{id}/versions` | knowledge:manage | Multipart `file`: new DRAFT version |
| POST | `/api/v1/knowledge/documents/{id}/withdraw` | knowledge:manage | `{"comment"}`: take the current version out of retrieval |
| GET | `/api/v1/knowledge/versions/{id}/chunks` | knowledge:manage | Chunk preview with page, heading and injection flags |
| POST | `/api/v1/knowledge/versions/{id}/approve` · `/reject` | knowledge:manage | `{"comment"}`. Approval archives the previous version; rejection needs a comment |
| POST | `/api/v1/knowledge/reindex` | knowledge:manage | Re-embed versions from another model, or that failed |

Errors: 400 for invalid files or review rules, 409 for a duplicate file, 503 when the embedding
model or LLM is unavailable.

## LLM administration (`llm:configure`, ADMIN only)

See [llm_integration.md](llm_integration.md). Changes apply on the next LLM call. API keys are
never accepted or returned; providers reference an environment variable by name.

| Method | Path | Description |
|---|---|---|
| GET | `/api/v1/llm/providers` | Providers with `credential_status` (`configured`, `missing`, `not_required` or `invalid_name`) and circuit state |
| POST | `/api/v1/llm/providers` | Add a provider: `name`, `kind`, `base_url`, `api_key_env`, `default_model`, `is_local`, ... 201 |
| GET · PATCH · DELETE | `/api/v1/llm/providers/{name}` | Read, update or delete (built-in and in-use providers can only be disabled) |
| GET | `/api/v1/llm/providers/{name}/models` | Models the provider reports (Ollama `/api/tags`, OpenAI-style `/models`) |
| POST | `/api/v1/llm/providers/{name}/test` | `{"model"?}` tiny live call: `ok`, `latency_ms`, `error_type`, `message` |
| GET | `/api/v1/llm/scopes` · `/scopes/available` | Configured scopes; valid scope names (`default` and the agents) |
| PUT · DELETE | `/api/v1/llm/scopes/{scope}` | `{"provider", "model", "fallbacks": [{"provider", "model"}], "temperature", "max_tokens", "timeout_seconds", "max_retries"}`. Deleting a scope makes it use `default` |
| GET | `/api/v1/llm/status` | Effective chain per scope, with why each target would be skipped |
| GET | `/api/v1/llm/usage?hours=24` | Calls, successes, latency and tokens per provider/model, plus recent attempts (no prompts) |
| POST | `/api/v1/llm/playground` | `{"prompt", "system"?, "scope"?, "max_tokens"?}` through the full pipeline: text, provider, model, tokens, attempts, PII count, injection flags |

## Investigations and agents

Runs execute in the background; poll the detail endpoint. Workflow: [agent_workflows.md](agent_workflows.md).

| Method | Path | Permission | Description |
|---|---|---|---|
| POST | `/api/v1/investigations` | `investigations:run` | `{"alert_id"}` start (or re-run) the agent workflow. **202** `{id, case_number, status, run_status, run_count}`; 404 unknown alert; 409 run already in progress; 429 all run slots busy |
| POST | `/api/v1/investigations/{id}/rerun` | `investigations:run` | Re-run; earlier runs are kept (`run` number); 400 if CLOSED |
| GET | `/api/v1/investigations?status&limit&offset` | `investigations:read` or `read_assigned` | `status` matches the case status or the run status. Investigators see only cases assigned to them |
| GET | `/api/v1/investigations/{id}` | as above (404 if not assigned) | Case, alert, `run_status`, `report` (summary, findings, timeline, `likely_scenario`, `rule_based_scenario`, warnings, disclaimer), `state`, `executions`, `evidence`, `approval_requests` (PENDING), `notes` |
| POST | `/api/v1/investigations/{id}/notes` | `investigations:note` | `{"text"}` (3-4000 chars). 201 |
| PUT | `/api/v1/investigations/{id}/assignee` | `investigations:run` | `{"user_id"}` or `null` to unassign; assignee must have an investigation permission |
| GET | `/api/v1/agents/executions?limit` | `investigations:read` | Agent monitoring: agent, run, attempt, status, duration, provider/model, tokens, `is_mock`, error |

## Approvals and audit

Workflow and rules: [approval_workflow.md](approval_workflow.md). All actions are simulated.

| Method | Path | Permission | Description |
|---|---|---|---|
| GET | `/api/v1/approvals?status&action_type&investigation_id&limit&offset` | `approvals:read` | Requests, newest first |
| GET | `/api/v1/approvals/{id}` | `approvals:read` | Request with case context, the target's current state, `can_decide` and `cannot_decide_reason` for you |
| POST | `/api/v1/approvals/{id}/decision` | `approvals:decide` | `{"decision": "APPROVE"\|"REJECT", "comment"}` (5-2000 chars). Approve then executes the simulated action. 403 four-eyes; 409 already decided. If execution fails: 200 with `status: APPROVED` and `execution_error` |
| POST | `/api/v1/approvals/{id}/execute` | `approvals:decide` | Retry an APPROVED request. 409 if already executed; 400 if it fails again |
| POST | `/api/v1/investigations/{id}/actions` | `investigations:recommend` | `{"action_type": FREEZE_TRANSACTION\|BLOCK_CARD\|BLOCK_BENEFICIARY\|BLOCK_ACCOUNT, "justification"}`; the target comes from the alerted transaction. 201; 400 not applicable or case closed; 409 duplicate |
| POST | `/api/v1/investigations/{id}/close-request` | `investigations:recommend` | `{"outcome": CONFIRMED_FRAUD\|FALSE_POSITIVE, "comment"}`. 201; 400 while other requests are open; 409 if a close request is open or a run is in progress |
| GET | `/api/v1/investigations/{id}/history` | `investigations:read` or `read_assigned` | Lifecycle events of the case |
| GET | `/api/v1/audit?action&actor_id&entity_type&entity_id&outcome&since&until&limit&offset` | `audit:read` | Audit events, newest first |
| GET | `/api/v1/audit/actions` | `audit:read` | Distinct action names (for filters) |

## Customer confirmations (simulation)

New transactions at or above `AUTO_HOLD_MIN_CATEGORY` (default `CRITICAL`) are set to `HELD` and get
a challenge; `POST /api/v1/transactions` then returns `status: HELD` and `challenge_id`. Challenge
statuses: `PENDING`, `CONFIRMED`, `REJECTED`, `EXPIRED` (after `CHALLENGE_EXPIRY_MINUTES`; evaluated on
read), `RELEASED`, `KEPT`. Nothing is sent to anyone.

| Method | Path | Permission | Description |
|---|---|---|---|
| GET | `/api/v1/confirmations?status&customer_id&limit&offset` | `alerts:read` | Held payments with message, transaction status, risk, alert status, result; `counts` per status |
| GET | `/api/v1/confirmations/{id}` | `alerts:read` | One challenge |
| POST | `/api/v1/confirmations/{id}/resolve` | `alerts:triage` | `{"decision": "RELEASE"\|"KEEP", "comment"}` (5+ chars). Only while `PENDING`/`EXPIRED` and the transaction is `HELD`; else 409 |
| GET | `/api/v1/simulator/inbox?customer_id&limit` | `transactions:ingest` | The customer's simulated inbox. 404 in production |
| POST | `/api/v1/simulator/confirmations/{id}/answer` | `transactions:ingest` | `{"answer": "YES"\|"NO"}`, single use (409 if answered or expired). YES: transaction `FLAGGED`, alert `DISMISSED`. NO: customer-authorised `FREEZE_TRANSACTION` + `BLOCK_CARD` (or `BLOCK_BENEFICIARY`) executed through the policy engine, case opened, alert `UNDER_INVESTIGATION`. 404 in production |

## Knowledge graph (`transactions:read`)

Read-only; ids only, no names. Rules and fields: [knowledge_graph.md](knowledge_graph.md).

| Method | Path | Description |
|---|---|---|
| GET | `/api/v1/graph/stats` | Nodes and edges by type, ring count, source row counts, `build_seconds`, `built_at` |
| GET | `/api/v1/graph/rings?min_score` | Suspected rings, best first: `ring_id`, `members`, `payers`, `collectors`, shared devices/IPs/payees, inflow, pass-through ratio, `score`, `rule`, `reasons` |
| GET | `/api/v1/graph/rings/{ring_id}` | One ring (`RING-` + 8 hex; 422 otherwise, 404 if unknown) plus a display `subgraph` |
| GET | `/api/v1/graph/customers/{id}` | `shared` links, `inbound` money per account, `money_paths`, `ring`, `subgraph`. 404 if unknown |
| GET | `/api/v1/graph/transactions/{id}` | What the Knowledge Graph agent sees: `entities`, `links`, `suspicious`, `paths`, `sources`, `ring`, `subgraph`. 404 if unknown |

## User administration (`users:manage`, ADMIN only)

| Method | Path | Description |
|---|---|---|
| GET | `/api/v1/users?limit&offset` | List users (never includes password hashes) |
| POST | `/api/v1/users` | `{"username", "email", "full_name", "password", "roles": [...]}`. 201 |
| GET | `/api/v1/users/{id}` | One user |
| PATCH | `/api/v1/users/{id}` | Any of `email`, `full_name`, `is_active`, `roles`. Role or status changes end the user's sessions |
| POST | `/api/v1/users/{id}/reset-password` | `{"new_password"}`. 204; sessions end; lockout cleared |
| POST | `/api/v1/users/{id}/unlock` | Clear the lockout |
| POST | `/api/v1/users/{id}/revoke-sessions` | Sign the user out everywhere. 204 |
| GET | `/api/v1/roles` | Roles with their permissions |

Unknown body fields are rejected with 422.

## Errors

| Status | When |
|---|---|
| 400 | Business rule, e.g. demoting the last ADMIN or a wrong current password |
| 401 | Missing, invalid, expired or revoked token; bad credentials (always the same message). Includes `WWW-Authenticate: Bearer` |
| 403 | Authenticated but missing a permission (audited as `ACCESS_DENIED`) |
| 404 | Unknown entity |
| 409 | Duplicate username or email |
| 422 | Validation error, `[{"loc", "msg"}]`. Raw input (e.g. passwords) is never echoed |
| 429 | Rate limited. Includes `Retry-After` |
| 500 | `{"detail": "Internal error"}`. Details are logged server-side only |

Every response carries `X-Request-ID`. API responses carry `Cache-Control: no-store`.
Responses never include `password_hash`, refresh-token hashes, or the synthetic ground-truth fields
`is_fraud_label`, `fraud_pattern` and `is_synthetic_mule`.

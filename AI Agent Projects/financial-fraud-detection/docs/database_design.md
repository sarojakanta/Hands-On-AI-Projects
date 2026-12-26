# Database Design

SQLAlchemy 2.0 ORM models in `models/`, migrations in `alembic/versions/`. SQLite now; the
schema is portable to PostgreSQL by changing `DATABASE_URL`.

## Portability decisions

| Concern | Choice |
|---|---|
| Timestamps | `UTCDateTime` (`database/types.py`): rejects naive datetimes on write and returns aware UTC on read, because SQLite drops timezone information |
| Enums | Non-native enums (`VARCHAR` + `CHECK`), so there are no PostgreSQL `ENUM` types to migrate |
| Money | `NUMERIC(18,2)` read as `Decimal`, never float |
| JSON | `sa.JSON` (TEXT on SQLite, JSON on PostgreSQL; can become JSONB later) |
| Constraint names | Deterministic naming convention, so Alembic can alter or drop them on every backend |
| SQLite | `PRAGMA foreign_keys=ON` and WAL mode set per connection; Alembic batch mode |
| IDs | Business-readable string IDs for banking entities (`CUST-000001`, `TXN-00000001`); UUIDs for platform entities |

## Entity relationship diagram

```mermaid
erDiagram
    users }o--o{ roles : user_roles
    users ||--o{ refresh_tokens : sessions
    users ||--o{ revoked_access_tokens : denylist
    roles }o--o{ permissions : role_permissions
    customers ||--o{ accounts : owns
    customers ||--o{ cards : holds
    accounts ||--o{ cards : funds
    customers ||--o{ beneficiaries : registers
    accounts |o--o{ beneficiaries : "internal_account_id"
    customers ||--o{ customer_login_events : logs_in
    customers ||--o{ transactions : makes
    accounts ||--o{ transactions : debits
    cards |o--o{ transactions : used_in
    merchants |o--o{ transactions : paid_to
    beneficiaries |o--o{ transactions : paid_to
    transactions ||--o{ fraud_alerts : raises
    fraud_alerts ||--|| investigations : opens
    users |o--o{ investigations : assigned
    investigations ||--o{ agent_executions : tracks
    investigations ||--o{ investigation_evidence : collects
    investigations |o--o{ approval_requests : proposes
    users |o--o{ approval_requests : decides
    knowledge_documents ||--o{ document_versions : versions
    document_versions |o--o{ investigation_evidence : cited_by
    users |o--o{ model_configurations : updates
```

`audit_logs` is append-only and references actors and entities by ID (no FK), so it survives
entity deletion.

## Tables

| Table | Purpose | Notable constraints and indexes |
|---|---|---|
| `users`, `roles`, `permissions`, `user_roles`, `role_permissions` | RBAC. Hash column for Argon2 (Phase 2), lockout fields | unique username/email/role name/permission code |
| `customers` | Synthetic bank customers | unique email; `is_synthetic_mule` is generator-only and never exposed |
| `accounts` | Bank accounts | unique account number; balance floor check |
| `cards` | Debit/credit cards | masked PAN only, no full PAN or CVV |
| `merchants` | Card acceptors with MCC and risk flag | index on MCC |
| `beneficiaries` | Payees per customer; `internal_account_id` links payees at this bank (mule detection) | unique (customer, account number) |
| `customer_login_events` | Online-banking logins (device, IP, location, outcome) | indexes on customer, time, device, IP |
| `transactions` | All money movements | `amount > 0`; composite (account, time) and (customer, time) indexes; device/IP indexes for graph queries; `risk_score`/`risk_category`/`risk_factors` set by the risk engine; `is_fraud_label`/`fraud_pattern` hold ground truth for ML training only |
| `fraud_alerts` | Scored suspicious transactions with explainable factors | score 0-100 check |
| `investigations` | Case, status, report, LangGraph state snapshot, notes | one investigation per alert |
| `agent_executions` | Per-agent run: status, attempt, timing, provider/model, tokens, error | (investigation, agent) index |
| `investigation_evidence` | Evidence items with optional document citation | |
| `approval_requests` | Human-in-the-loop queue | unique `idempotency_key` prevents duplicate execution |
| `audit_logs` | Who did what, when, and with what outcome | indexes on time, actor, action, entity |
| `knowledge_documents`, `document_versions` | RAG documents, `allowed_roles`, version, SHA-256, processing and approval status | unique (document, version) |
| `model_configurations` | LLM provider/model per scope (`default` or agent name). **No API keys stored** | unique scope |

### Authentication tables (migration 0002)

| Table / column | Purpose |
|---|---|
| `users.token_version` | Embedded in each access token as `ver`; incrementing it invalidates all of the user's access tokens |
| `refresh_tokens` | SHA-256 hash of each opaque refresh token, `family_id` per login, expiry, revocation reason (`rotated`, `logout`, `reuse_detected`, ...), replacement link |
| `revoked_access_tokens` | `jti` denylist for access tokens revoked before expiry (logout) |

### Risk scoring tables (migration 0003)

| Table / column | Purpose |
|---|---|
| `transactions.risk_factors`, `transactions.scored_at` | The explanation (factors whose points add up to the score) and the time of the last scoring |
| `fraud_alerts.transaction_id` | Now **unique**: at most one alert per transaction, so re-scoring updates and never duplicates |
| `fraud_alerts.rule_score`, `ml_score`, `anomaly_score` | The score components |
| `fraud_alerts.model_version`, `config_version` | Exactly which model and configuration produced the score |
| `risk_engine_settings` | Append-only, versioned risk configuration (thresholds, weights, rule overrides). The highest version is active; the unique version column makes concurrent writers fail cleanly |
| `ml_models` | Model registry: version, metrics, artefact directory, **SHA-256 per artefact** (checked before loading), single `is_active` row |

### LLM tables (migration 0004)

| Table / column | Purpose |
|---|---|
| `llm_providers` | Endpoint per provider: kind, base URL, **name** of the API-key env var (never the key), enabled, local, PII masking, default model, timeout, retries, structured-output mode |
| `model_configurations.fallbacks` | Ordered fallback chain `[{provider, model}]`; replaces the unused single `fallback_provider` and `fallback_model` columns |
| `llm_call_logs` | One row per attempt: provider, model, status, error type, latency, tokens, masked-PII count, injection flags. No prompt or response text |

### Knowledge tables (migration 0005)

| Table / column | Purpose |
|---|---|
| `knowledge_documents.current_version` | Version number that retrieval uses; `0` until one is approved |
| `knowledge_documents.allowed_roles` | Roles allowed to retrieve the document; mirrored as `role_<ROLE>` flags on every vector chunk |
| `document_versions.uploaded_by_id`, `review_comment` | Who uploaded it, and the reviewer's approval or rejection comment |
| `document_versions.embedding_model` | Embedder the chunks were created with; a mismatch blocks approval until re-indexed |
| `document_versions.extra_metadata` | Page count, character count, injection flags |

Vectors and chunk text live in ChromaDB (`data/chroma/`), one collection per embedding model. Original files live in `data/uploads/<document_id>/v<n>.<ext>`.

### Agent run tables (migration 0006)

| Table / column | Purpose |
|---|---|
| `investigations.run_status` | `PENDING`, `RUNNING`, `COMPLETED`, `PARTIAL` or `FAILED` for the latest run (indexed) |
| `investigations.run_count`, `run_started_at`, `run_finished_at`, `run_error`, `started_by_id` | Run tracking; a re-run increments `run_count` |
| `investigations.state`, `report`, `summary` (columns from 0001, now filled by runs) | Final shared state (findings per agent, warnings), the report and its executive summary |
| `agent_executions.run_number` | Which run the attempt belongs to (earlier runs are kept) |
| `agent_executions.is_mock` | The agent's narrative came from the mock LLM |
| `llm_providers.context_window` | Token window sent to the provider (Ollama `num_ctx`); prompts that do not fit are refused. Seeded 4096 for Ollama |

The migration also raises the seeded Ollama timeout from 180 s to 270 s (only if it was still 180).

### Approval execution (migration 0007)

| Table / column | Purpose |
|---|---|
| `approval_requests.requested_by_user_id` | The human the request was made for (the run starter for agent proposals); used by the four-eyes rule. Backfilled from `investigations.started_by_id` |
| `approval_requests.execution_result` | Simulated effect: `before`/`after` values, time, `simulated: true` |
| `approval_requests.execution_error` | Last execution failure; the request stays APPROVED for a retry |
| `investigations.outcome` | `CONFIRMED_FRAUD` or `FALSE_POSITIVE`, set when a close request is executed |

Existing columns now used: `approval_requests.decided_by_id`, `decided_at`, `decision_comment`,
`executed_at`; `investigations.closed_at`.

### Rate-limit counters (migration 0008)

`rate_limit_counters(key, window, count)`, primary key `(key, window)`: per-minute counters for login
and refresh attempts when `RATE_LIMIT_STORE=database`. Updated with one atomic upsert per attempt;
windows older than the previous one are pruned at startup and by `cleanup-tokens`.

### Customer confirmations (migration 0009)

| Table / column | Purpose |
|---|---|
| `transactions.status` | New value `HELD` (CHECK constraint `ck_transactions_transactionstatus` recreated). Re-scoring never changes it |
| `customer_challenges` | One simulated "Was this you?" per held transaction (unique `transaction_id`): `customer_id`, `alert_id`, `channel` (`IN_APP`), `message`, `status` (`PENDING`, `CONFIRMED`, `REJECTED`, `EXPIRED`, `RELEASED`, `KEPT`), `expires_at`, `answered_at`, analyst `resolved_by_id`/`resolved_at`/`resolution_comment`, `result` (case, approvals, final status) |

Downgrade sets `HELD` transactions back to `FLAGGED` and drops the table.

SQLite runs with `journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=15000` and foreign keys on.
`python -m app.cli backup-db` makes an online copy with SQLite's backup API (see [operations.md](operations.md)).
Evidence rows link to `document_versions` for cited policies; proposed actions are
`approval_requests` in `PENDING` with a unique idempotency key.

## Migrations

```powershell
.\.venv\Scripts\python -m app.cli init-db             # upgrade head + reference data
.\.venv\Scripts\alembic revision --autogenerate -m "..."
.\.venv\Scripts\alembic downgrade -1
```

A test (`test_models_and_migrations_have_no_drift`) fails if the models and the migrations differ.

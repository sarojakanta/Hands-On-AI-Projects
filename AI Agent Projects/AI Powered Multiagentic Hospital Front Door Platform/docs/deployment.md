# Deployment considerations

The repository targets local development and demos. Before any real deployment:

## Must change

| Area | Local default | Production |
|---|---|---|
| Data | synthetic seed | real data only after a privacy impact assessment, DPA/BAA with vendors and legal review |
| OTP | `DEMO_SHOW_OTP=true`, mock SMS | `DEMO_SHOW_OTP=false`, a real SMS provider behind `MessagingGateway` |
| Insurer | `MockInsurerGateway` | real TPA / payer API with mutual TLS and contract terms |
| Secrets | `.env` | vault / cloud secret manager; rotate `SECRET_KEY` (invalidates tokens) |
| Staff auth | local passwords | OIDC (`OIDC_JWKS_URL`, `OIDC_ISSUER`, `OIDC_AUDIENCE`) with MFA at the IdP; disable local accounts |
| LLM | any | a provider with a data-processing agreement, or self-hosted Ollama; consider `LLM_ALLOW_EXTERNAL=false` |
| Transport | HTTP on localhost | TLS termination at a reverse proxy, HSTS, restricted CORS |

## Database

The schema is managed by Alembic with batch mode (SQLite friendly) and a naming convention. To move to PostgreSQL:
set `DATABASE_URL=postgresql+psycopg://…`, install the driver, run `alembic upgrade head`. The partial unique index
for double-booking protection already declares `postgresql_where`. Use connection pooling, encryption at rest,
backups with point-in-time recovery, and back up before every migration.

## Scaling

* Rate limiting is in-memory (`SlidingWindowLimiter`). Use Redis for more than one API instance.
* The MCP servers run as stdio subprocesses of each API instance. For independent scaling, switch the servers to the SDK's streamable HTTP transport behind mTLS and keep the capability-token model unchanged.
* Move ChromaDB to a server deployment or a managed vector store and run ingestion as a CI job when approved documents change. Document approval stays a human, reviewed step.
* Run the reminder job (`Orchestrator.run_due_reminders`) from a scheduler (cron / Celery beat) rather than the admin endpoint.
* Add push updates for staff decisions (WebSocket or SSE) instead of "check for updates".

## Operations

* Ship structured logs (already PII-redacted) to a central store, and protect the audit table from modification (append-only role, periodic export).
* Monitor: MCP server health, LLM provider errors and fallbacks, OTP failure rates, denied events (`/staff/dashboard` already counts the last 24 h), approval queue age, critical tickets.
* Alert on emergency tickets in real time (pager / phone tree). The chat guidance is not a substitute for a staffed emergency process.
* Containerisation (not included by design): one image for the API (which spawns the MCP servers) and one per Streamlit app. Run them read-only with a non-root user.

## Clinical and regulatory

This system is an administrative assistant. Any change that touches clinical content needs clinical governance.
Implemented security features do not by themselves make a deployment compliant with HIPAA, ABDM, DPDP Act 2023,
GDPR or similar regimes.

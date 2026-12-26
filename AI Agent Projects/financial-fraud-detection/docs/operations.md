# Operations Runbook

How to run, monitor, back up and recover the platform. Commands are for Windows PowerShell from the
project folder; prefix them with `.\.venv\Scripts\`.

## 1. Processes

| Process | Command | Notes |
|---|---|---|
| API | `uvicorn app.main:app --host 127.0.0.1 --port 8000` | Run **one** process: agent runs, run slots and the graph cache live in it. Startup marks runs left RUNNING by a previous stop as FAILED |
| Dashboard | `streamlit run dashboards/streamlit_app.py` | Talks to the API only (`API_BASE_URL`) |
| Ollama | `ollama serve` | Default LLM and embeddings. Without it agents fall back to the mock LLM and knowledge search returns 503 |

If you must run several API processes, set `RATE_LIMIT_STORE=database` (shared login limits) and
`RECOVER_RUNS_ON_STARTUP=false`. Note that the per-process run limit then applies per process.

## 2. Health

| Check | Meaning |
|---|---|
| `GET /health` | Liveness: the process answers and the database responds (503 if not) |
| `GET /health/ready` | Readiness: `database`, `schema` (migrations at head), `data`, `fraud_model`, `knowledge`, `llm`. 503 only if the database or schema is unusable; the others are `warn:` lines because the platform degrades (rules-only scoring, mock LLM) |

Logs are JSON on stdout (`LOG_JSON=true`), one `request` line per call with `request_id`, path
(no query string), status, duration and user id. Secrets are redacted.

## 3. Routine tasks

| Task | Command | When |
|---|---|---|
| Back up | `python -m app.cli backup-db --keep 14` (`--with-files` also zips models, uploads and the vector store) | Daily, and before every upgrade. Safe while the API runs; checks the copy with `PRAGMA integrity_check` |
| Token cleanup | `python -m app.cli cleanup-tokens` | Runs at every API start; run it manually only if the API stays up for weeks |
| Re-score | `python -m app.cli score-all` (about 14 s for 25k transactions) | After a risk-settings change |
| Retrain | `python -m app.cli train-model` | After loading new labelled data |
| Re-index | `python -m app.cli reindex-knowledge` | After changing the embedding model |
| Dependency scan | `python -m pip_audit` | Before a release (see [security_architecture.md](security_architecture.md#accepted-dependency-advisories)) |

## 4. Upgrade

1. `python -m app.cli backup-db`
2. Stop the API and the dashboard.
3. Update the code, then `pip install -r requirements.txt`.
4. `python -m app.cli init-db` (applies new migrations; existing data is kept).
5. Start the API, check `GET /health/ready` shows `schema: ok`, start the dashboard.

## 5. Restore

1. Stop the API.
2. Copy the backup over the database:
   `Copy-Item data\backups\backup_<time>.db data\fraud_platform.db` (remove `fraud_platform.db-wal` and
   `-shm` if present).
3. If you used `--with-files`, unzip `files_<time>.zip` into `data\`.
4. `python -m app.cli init-db` (brings an older backup up to the current schema), then start the API.

## 6. Incidents

| Symptom | Action |
|---|---|
| Investigation stuck in RUNNING | Restart the API (startup marks it FAILED, audit `INVESTIGATION_RUN_INTERRUPTED`), then **Re-run agents** |
| Agents use the mock LLM | `ollama ps`: another app using a different model makes Ollama swap models. See [agent_workflows.md](agent_workflows.md#6-performance-on-a-laptop-cpu-measured) |
| `database is locked` | Writers wait up to 15 s (`busy_timeout`). Persisting errors mean an external tool holds the file; close it |
| Many 429s | Login: 10 per minute per client IP. Behind a reverse proxy set `TRUSTED_PROXIES` or every user shares the proxy's limit |
| 413 Request body too large | API bodies are limited to `MAX_REQUEST_BODY_KB` (1 MB); uploads to `RAG_MAX_UPLOAD_MB` (20 MB) |
| Approved action shows `execution_error` | Fix the cause, then **Retry execution** in the Approval Queue (it never runs twice) |
| Suspected account compromise | ADMIN: Users page → revoke sessions (all tokens of that user end at once); review the Audit Log for the user id |

## 7. Production checklist

The settings validation refuses to start in `ENVIRONMENT=production` without: a `JWT_SECRET_KEY` of
the right length, `DEBUG=false`, `APPROVAL_FOUR_EYES=true`, `LOG_JSON=true` and no development LLM
timeout overrides. `CORS_ORIGINS="*"` is refused in every environment. Also:

- [ ] TLS in front of the API (HSTS is sent in production); set `TRUSTED_PROXIES` to the proxy address.
- [ ] `CORS_ORIGINS` lists only the dashboard URL.
- [ ] Remove the temporary development lines from `.env` (`LLM_TIMEOUT_OVERRIDE_SECONDS`, ...).
- [ ] Create named users with `create-user`; `seed-demo-users` is disabled in production.
- [ ] Daily `backup-db`, stored off the machine.
- [ ] Remember: this is a POC on synthetic data; it connects to no banking system.

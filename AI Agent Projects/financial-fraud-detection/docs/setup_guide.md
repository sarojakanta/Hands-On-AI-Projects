# Setup Guide (Windows / PowerShell)

## Prerequisites

- Python **3.12** (3.12+ is supported; 3.12 is recommended because later phases depend on
  chromadb, xgboost and sentence-transformers wheels).
- Git.

## Install

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python -m pip install --upgrade pip
.\.venv\Scripts\python -m pip install -r requirements-dev.txt
Copy-Item .env.example .env      # optional; defaults work without it
```

`requirements.lock` pins the exact versions verified for this phase:
`pip install -r requirements.lock`.

## Initialise the database and load synthetic data

```powershell
.\.venv\Scripts\python -m app.cli init-db          # Alembic upgrade head + roles/permissions
.\.venv\Scripts\python -m app.cli seed             # ~25k transactions, about 15 s
.\.venv\Scripts\python -m app.cli seed --replace   # regenerate and reload
.\.venv\Scripts\python -m app.cli generate-data    # CSV export to data/synthetic/
```

Options: `--seed`, `--customers`, `--days` (defaults come from `SYNTHETIC_*` settings). The same
seed and options always produce the same dataset.

## Set a JWT key and create users

Without `JWT_SECRET_KEY` the API uses a random key per start, so every restart signs everyone out.
Set a stable key once:

```powershell
Copy-Item .env.example .env
$key = .\.venv\Scripts\python -c "import secrets; print(secrets.token_urlsafe(64))"
(Get-Content .env) -replace '^JWT_SECRET_KEY=.*', "JWT_SECRET_KEY=$key" | Set-Content .env
```

Create users:

```powershell
.\.venv\Scripts\python -m app.cli seed-demo-users   # admin / analyst / investigator / viewer, passwords printed once
.\.venv\Scripts\python -m app.cli create-user --username jdoe --email jdoe@example.com --role FRAUD_ANALYST
```

`create-user` prompts for the password (or reads `FRAUD_PLATFORM_NEW_PASSWORD`). Passwords need
12+ characters and three of: lowercase, uppercase, digit, symbol.

## LLM (Ollama by default)

Install [Ollama](https://ollama.com), then `ollama pull llama3.1`. `init-db` seeds:
- Ollama (`http://localhost:11434`, `llama3.1:latest`) as the default model, with a mock fallback;
- OpenAI, Anthropic, Groq and OpenRouter, all disabled.

To use a cloud model, add its key to `.env` (for example `ANTHROPIC_API_KEY=...`). Then, in the
dashboard's **LLM Settings**, enable the provider, click **Test connection** and choose models per
agent. No restart is needed. Details: [llm_integration.md](llm_integration.md).

## Knowledge base (RAG)

```powershell
ollama pull qwen3-embedding:0.6b                   # default embedding model
.\.venv\Scripts\python -m app.cli seed-knowledge     # 8 fictional sample policies, approved
```

Upload your own PDF, DOCX, TXT or Markdown files on the **Knowledge Base** page (ADMIN). A new
upload is a draft until approved. To use in-process Sentence Transformers instead of Ollama, set
`RAG_EMBEDDING_PROVIDER=sentence_transformers` and `RAG_EMBEDDING_MODEL=sentence-transformers/all-MiniLM-L6-v2`,
then run `python -m app.cli reindex-knowledge`. Details: [rag_architecture.md](rag_architecture.md).

## Train the fraud model and score transactions

```powershell
.\.venv\Scripts\python -m app.cli train-model   # train + activate, then re-score all (about 1 min)
.\.venv\Scripts\python -m app.cli score-all     # re-score only, e.g. after changing the risk config
```

Until a model is trained, transactions are scored by the rules alone; the dashboard says so.
Rerun `train-model` after `seed --replace`. Model files are written to `data/models/<version>/`.

## Network analysis

No setup: the knowledge graph is built in memory on first use (about 1 s for the default data) and
rebuilt when data changes. Open **Network Analysis** in the dashboard, or `GET /api/v1/graph/rings`.

## Agent investigations

Open an alert on **Fraud Alerts** and press **Start investigation**, then follow progress on the
**Investigations** page (press **Refresh**). Or run one synchronously:

```powershell
.\.venv\Scripts\python -m app.cli investigate --alert <alert-id> --as-user analyst
```

With Ollama on a laptop CPU a run takes about 12-15 minutes (1-4 minutes per LLM agent). On slow
hardware, add development overrides to `.env` (remove them when done):

```
LLM_TIMEOUT_OVERRIDE_SECONDS=1200
LLM_DEADLINE_OVERRIDE_SECONDS=1500
INVESTIGATION_DEADLINE_SECONDS=3600
```

Details: [agent_workflows.md](agent_workflows.md).

Proposed actions appear in the **Approval Queue**. Because of the four-eyes rule, approve them as a
different user than the one who started the run (for example start as `analyst`, approve as `admin`).
Approved actions are simulated. Details: [approval_workflow.md](approval_workflow.md).

## Run

Use two terminals:

```powershell
.\.venv\Scripts\uvicorn app.main:app --host 127.0.0.1 --port 8000
.\.venv\Scripts\streamlit run dashboards/streamlit_app.py
```

- API docs: http://127.0.0.1:8000/docs (use **Authorize** to sign in)
- Dashboard: http://localhost:8501 (sign in with a user created above)

## Configuration

Every setting is an environment variable (or `.env` entry); see `.env.example`.

| Variable | Default | Notes |
|---|---|---|
| `DATA_DIR` | `./data` | SQLite DB, CSV exports, later ChromaDB and uploads |
| `DATABASE_URL` | empty → `sqlite:///DATA_DIR/fraud_platform.db` | Set a PostgreSQL URL later |
| `API_BASE_URL` | `http://127.0.0.1:8000` | Where the dashboard finds the API |
| `CORS_ORIGINS` | `["http://localhost:8501"]` | JSON list |
| `LOG_LEVEL` / `LOG_JSON` | `INFO` / `true` | JSON logs to stdout |
| `SYNTHETIC_SEED` / `SYNTHETIC_CUSTOMERS` / `SYNTHETIC_DAYS` | `42` / `200` / `90` | Dataset size |
| `JWT_SECRET_KEY` | empty (ephemeral key) | Required in production; 32+ chars for HS256 |
| `ACCESS_TOKEN_EXPIRE_MINUTES` / `REFRESH_TOKEN_EXPIRE_DAYS` | `15` / `7` | Token lifetimes |
| `MAX_FAILED_LOGINS` / `LOCKOUT_MINUTES` | `5` / `15` | Account lockout |
| `LOGIN_RATE_LIMIT_PER_MINUTE` / `API_RATE_LIMIT_PER_MINUTE` | `10` / `600` | Per client IP |
| `LLM_TIMEOUT_OVERRIDE_SECONDS` / `LLM_DEADLINE_OVERRIDE_SECONDS` | `0` / `0` (off) | Development only: replace every provider timeout / scope deadline from LLM Settings at runtime |
| `INVESTIGATION_DEADLINE_SECONDS` | `1800` | Whole agent run |
| `MAX_CONCURRENT_INVESTIGATIONS` / `AGENT_MAX_ATTEMPTS` / `AGENT_MAX_STEPS` | `2` / `2` / `40` | Agent limits |
| `MAX_PROPOSED_ACTIONS` / `COMPLIANCE_AMOUNT_THRESHOLD` | `4` / `10000` | Action proposals per run; compliance trigger |
| `APPROVAL_FOUR_EYES` | `true` | The requester (or run starter) cannot approve their own action; `false` only for one-person development |
| `MAX_REQUEST_BODY_KB` | `1024` | Larger request bodies get 413 (uploads: `RAG_MAX_UPLOAD_MB`) |
| `TRUSTED_PROXIES` | `[]` | JSON list of proxy IPs/CIDRs whose `X-Forwarded-For` is trusted |
| `RATE_LIMIT_STORE` | `memory` | `database` shares login limits between several API processes |
| `TOKEN_RETENTION_DAYS` | `7` | Expired token rows older than this are deleted at startup |
| `RECOVER_RUNS_ON_STARTUP` | `true` | Mark runs interrupted by a stop as FAILED; set `false` with several API processes |
| `RAG_EXACT_SEARCH_MAX_CHUNKS` | `20000` | Readable chunks ranked exactly up to this many |
| `GRAPH_MAX_HOPS` / `GRAPH_FLOW_WINDOW_HOURS` | `3` / `72` | Money path length; max delay between chained payments |
| `GRAPH_RING_MIN_MEMBERS` / `GRAPH_HUB_MAX_CUSTOMERS` / `GRAPH_VIEW_MAX_NODES` | `3` / `25` / `120` | Ring rule and display cap ([knowledge_graph.md](knowledge_graph.md)) |

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `[WinError 10013]` when starting uvicorn, or every endpoint returns `{"detail":"Not Found"}` | Another program already uses port 8000. Find it with `Get-NetTCPConnection -LocalPort 8000 -State Listen`, or use another port: `uvicorn app.main:app --port 8010` and `$env:API_BASE_URL="http://127.0.0.1:8010"` before starting Streamlit |
| Dashboard says "API unavailable" | Start the API, or check that `API_BASE_URL` matches its port. `GET /health/ready` lists what is missing (schema, model, knowledge, LLM) |
| `413 Request body too large` | Bodies above `MAX_REQUEST_BODY_KB`; document uploads above `RAG_MAX_UPLOAD_MB` |
| Investigation stuck in RUNNING after a crash | Restart the API: startup marks it FAILED; then re-run. More in [operations.md](operations.md) |
| Dashboard shows "No data loaded" | Run `python -m app.cli seed` |
| `Banking data already present` | Use `seed --replace` |
| `no such table` errors | Run `python -m app.cli init-db` |
| `database is locked` | Close other tools that hold the SQLite file open, such as DB browsers |
| Sign-in fails with the correct password | The account may be locked after 5 failed attempts (15 min). An admin can unlock it on the Users page or with `POST /api/v1/users/{id}/unlock` |
| "Too many login attempts" | Login rate limit (10 per minute per IP). Wait a minute |
| Everyone is signed out after an API restart | `JWT_SECRET_KEY` is not set; see above |
| `JWT_SECRET_KEY must be at least ... characters` | Use a longer key (32 for HS256, 48 for HS384, 64 for HS512) |
| No admin account | `python -m app.cli create-user --username admin --email admin@example.com --role ADMIN` |
| Dashboard says "No transactions scored yet" or "rules only" | Run `python -m app.cli train-model` |
| Log: "Active model failed integrity check; scoring with rules only" | A file in `data/models/<version>/` was changed or deleted. Run `train-model` to create a fresh model |
| LLM answers come from `mock` | Ollama is not running or the model is missing: run `ollama serve` and `ollama pull llama3.1`, then **Test connection** in LLM Settings. The playground's attempt list shows why each provider was skipped |
| LLM call times out | The first call loads the model (about 15-45 s). Raise the provider timeout or the scope deadline in LLM Settings, or use the `.env` overrides above. Using different models per agent, or another app using a different Ollama model at the same time, forces Ollama to swap models (`ollama ps` shows what is loaded) |
| Investigation report says "used the mock LLM" | Every Ollama attempt for that agent failed or timed out; the deterministic findings are still valid. Check `ollama ps` and the agent rows on the Investigations page, then **Re-run agents** |
| Provider shows `missing` credentials | Set its `*_API_KEY` in `.env` on the machine running the API. No restart is needed |
| Upload shows `FAILED` with "Cannot reach Ollama for embeddings" or "is '…' pulled?" | Start Ollama and run `ollama pull qwen3-embedding:0.6b`, then **Re-index now** on the Knowledge Base page (or `reindex-knowledge`) |
| Knowledge search returns 503 | The embedding model is unavailable; see the row above |
| A new document never appears in search | It is still a DRAFT; approve it on the Documents tab. Also check its allowed roles include yours |
| "Version was indexed with a different embedding model" | The embedding settings changed; run `python -m app.cli reindex-knowledge` |
| Answers have a "does not appear in the sources" warning | The model misquoted a figure. Read the cited source; a larger model (for example a cloud model in LLM Settings) misquotes less |
| `Cannot train: Too few labelled fraud transactions` | The dataset is too small; reseed with more customers (`seed --replace --customers 200`) |

# Performance (measured)

Measured with `scripts/benchmark.py` on a copy of the real data (24,878 transactions, 141 alerts),
in process through FastAPI's TestClient (no network), on a Ryzen 5 7520U laptop with 15.2 GB RAM and
no GPU. 30 calls per endpoint (10 for login and search). Re-run with:

```powershell
$env:DATA_DIR = "C:\temp\ffd_bench"; $env:DATABASE_URL = "sqlite:///C:/temp/ffd_bench/fraud_platform.db"
.\.venv\Scripts\python scripts/benchmark.py --json bench.json
```

(copy `data\` to that folder first; the script refuses to run on `data\` itself.)

## API latency

| Endpoint | p50 ms | p95 ms |
|---|---|---|
| `POST /auth/token` (Argon2 verify, deliberately slow) | 136 | 203 |
| `GET /health/ready` | 18 | 24 (first call 891: Ollama probe) |
| `GET /data/risk-summary` | 23 | 33 |
| `GET /transactions?limit=100` | 24 | 30 |
| `GET /alerts?limit=100` | 32 | 44 |
| `GET /alerts/{id}` | 19 | 25 |
| `GET /transactions/{id}/risk` (scores one transaction live) | 75 | 137 |
| `GET /customers/{id}/behaviour` | 25 | 31 |
| `GET /graph/transactions/{id}` | 87 | 100 |
| `GET /graph/rings` | 48 | 52 |
| `GET /approvals` | 18 | 23 |
| `GET /audit?limit=100` | 21 | 25 |
| `POST /knowledge/search` | 2,815 | 11,268 |

Knowledge search time is almost entirely the Ollama embedding call for the query on CPU; the slowest
call included loading the embedding model. Ranking itself is exact over the readable chunks (see
[rag_architecture.md](rag_architecture.md)).

## Batch jobs

| Job | Time |
|---|---|
| Re-score all 24,878 transactions | 14.0 s (about 1,780 per second) |
| Knowledge graph build + ring detection (cold) | 1.3 s |
| Full investigation, 9 agents, mock LLM | 6.2 s |
| Full investigation with Ollama `llama3.1` 8B on CPU | 12-16 min when Ollama is otherwise idle ([agent_workflows.md](agent_workflows.md)) |
| Full test suite (535 tests) | about 2.5 min |

## Where the limits are

* The LLM dominates: each agent call is 1.5-4.5 minutes on this CPU. Everything else is sub-second.
* Two concurrent runs by default (`MAX_CONCURRENT_INVESTIGATIONS`); more would only queue on Ollama.
* SQLite in WAL mode with a 15 s busy timeout handles the background agent writes and API requests
  of one API process (a test runs 4 concurrent writers × 25 commits without errors). A multi-user
  deployment would move to PostgreSQL (`DATABASE_URL`; the models and migrations are portable).

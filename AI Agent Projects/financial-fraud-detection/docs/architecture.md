# Architecture

This document describes the target architecture for all phases and marks what exists today.
Status legend: **[P1]** implemented in Phase 1, **[Pn]** planned for phase *n*.

## 1. Style: modular monolith

A single deployable Python codebase with strict package boundaries. FastAPI (backend) and
Streamlit (UI) run as **separate processes**. The UI talks to the backend only over HTTP, so
authorisation can never be bypassed through the UI and each process can become its own
container later.

```mermaid
flowchart LR
    subgraph UI["Streamlit UI (dashboards/)"]
        V[Views] --> C[ApiClient]
    end
    C -- HTTP/JSON + JWT --> API

    subgraph Backend["FastAPI process"]
        API[api/ routes] --> DEP[api/deps.py DI]
        DEP --> SVC[services/]
        SVC --> REPO[repositories/]
        REPO --> ORM[models/ + database/]
        SVC --> ML[ml/ rules + models]
        SVC --> ORCH[orchestration/ LangGraph]
        ORCH --> AG[agents/]
        AG --> PEP[security/ Policy Enforcement]
        PEP --> TOOLS[Agent tools]
        AG --> LLM[llm/ provider manager]
        AG --> RAG[rag/ retrieval]
        AG --> KG[knowledge_graph/]
    end
    ORM --> DB[(SQLite → PostgreSQL)]
    RAG --> VDB[(ChromaDB)]
    LLM --> EXT[Ollama / Claude / OpenAI / Groq / Mock]
```

## 2. Package responsibilities and dependency rules

| Package | Responsibility | May depend on | Status |
|---|---|---|---|
| `app/` | Settings, logging, app factory, CLI | everything (composition root) | P1 |
| `api/` | HTTP routes, request validation, DI wiring | `services`, `schemas` | P1 |
| `schemas/` | Pydantic request/response contracts | `models.enums` | P1 |
| `services/` | Business logic and use cases | `repositories`, `ml`, `orchestration`, `security` | P1-P3 (banking, users, risk, ingestion, alerts, behaviour) |
| `repositories/` | All DB queries (SQLAlchemy expressions only) | `models`, `database` | P1 |
| `models/` | SQLAlchemy ORM entities and enums | `database` | P1 |
| `database/` | Engine/session, base classes, portable types, reference data | `app.config` | P1 |
| `dashboards/` | Streamlit UI; HTTP only | `httpx`, `app.config` | P1-P3 (Overview, Transactions, Fraud Alerts, Users, Account) |
| `auth/` | OAuth2 password flow, JWT, Argon2, refresh/revocation | `repositories`, `security` | P2 (done) |
| `security/` | Policy Enforcement Engine, RBAC, audit, rate limiting; PII masking and LLM guardrails later | `models` | P2 (done), P4 |
| `ml/` | Point-in-time features, deterministic rules, behaviour profiles, XGBoost + IsolationForest, explainable scoring (no LLM; see [fraud_detection.md](fraud_detection.md)) | standard library, numpy, sklearn, xgboost | P3 (done) |
| `llm/` | Provider-neutral LLM manager: adapters, routing, fallbacks, retries, deadline, circuit breaker, PII masking, guardrails, LangChain bridge (see [llm_integration.md](llm_integration.md)) | `httpx`, `langchain-core` | P4 (done) |
| `rag/` | Validation, extraction, chunking, embeddings (Ollama / Sentence Transformers), ChromaDB store with role filters (see [rag_architecture.md](rag_architecture.md)) | `chromadb`, `pypdf`, `python-docx` | P5 (done) |
| `orchestration/` | LangGraph supervisor, shared state, execution limits (see [agent_workflows.md](agent_workflows.md)) | `agents` | P6 (done) |
| `agents/` | Specialised agents (READ / PREPARE only) | `llm`, `rag`, `knowledge_graph`, `security` | P6 (done) |
| `knowledge_graph/` | NetworkX entity graph built from explicit columns (no labels), cached per database; money paths and ring detection (see [knowledge_graph.md](knowledge_graph.md)) | `networkx`, `models` | P7 (done) |

Rules:
- Routes contain no business logic. Services contain no HTTP concepts.
- Only repositories issue queries. No raw SQL strings built from input.
- Agents never call repositories with write access directly; sensitive tools go through the
  Policy Enforcement Engine, and high-impact actions only create `ApprovalRequest` rows.
- Fraud classification is deterministic (rules + ML). LLM output is explanatory only and
  never changes a risk score.

## 3. Fraud workflow (target)

```mermaid
sequenceDiagram
    participant Src as Transaction source
    participant API as FastAPI
    participant Risk as Risk engine (rules + ML)
    participant Sup as LangGraph Supervisor
    participant Ag as Agents
    participant PEP as Policy Engine
    participant Q as Approval queue
    participant H as Analyst

    Src->>API: transaction
    API->>API: validate (Pydantic)
    API->>Risk: history + rules + ML
    Risk-->>API: score 0-100, category, factors
    alt score >= investigation threshold
        API->>Sup: start investigation (state)
        Sup->>Ag: transaction, behaviour, risk, KG, RAG, compliance
        Ag->>PEP: tool calls (READ/PREPARE)
        PEP-->>Ag: allowed / denied (audited)
        Ag-->>Sup: structured findings (validated)
        Sup->>Ag: reporting agent
        Sup->>Q: proposed actions (PENDING)
        H->>Q: approve / reject (RBAC + audit)
        Q->>PEP: EXECUTE (simulated, idempotent)
    end
```

## 4. Agent interface (implemented in Phase 6)

Each agent is a unit with typed input and output (`agents/base.py`):

```python
@dataclass
class AgentResult:
    findings: dict[str, Any]       # {"deterministic": ..., "llm": validated schema dump | None, "summary": ...}
    evidence: list[EvidenceItem]   # transaction, rule hits, ML score, behaviour, graph, document citations
    usage: LLMUsage | None         # provider, model, tokens, is_mock, used_fallback
    warnings: list[str]
    status: Literal["SUCCEEDED", "SKIPPED"]

class Agent(ABC):
    name: str
    uses_llm: bool
    def should_run(self, state, ctx: RunContext) -> tuple[bool, str]: ...
    def run(self, state, ctx: RunContext) -> AgentResult: ...
```

`RunContext` (`orchestration/context.py`) carries the acting user's principal, the policy engine,
the LLM manager, the knowledge index, the model registry and the run deadline, so every tool call
is authorised and audited as that user. Agents hold READ or PREPARE tools only, never EXECUTE.
The graph, limits and guardrails are described in [agent_workflows.md](agent_workflows.md).

## 5. Security risks and mitigations

| Risk | Mitigation | Phase |
|---|---|---|
| Unauthenticated API access | JWT + RBAC dependencies on every router (tested permission matrix) | P2 (done) |
| SQL injection | SQLAlchemy expressions with bound parameters only; input length/pattern limits (tested) | P1 |
| Secret leakage in logs | Redaction filter on all log records; `SecretStr` settings; query strings not logged | P1 |
| Data leakage in API | Response schemas allowlist fields; ground-truth fraud labels and mule flags are never returned (tested) | P1 |
| Brute-force login | Rate limiting, lockout, audit log | P2 (done) |
| Privilege escalation | Backend permission checks per endpoint and per agent tool (Policy Enforcement Engine); frontend checks are cosmetic | P2 (done) |
| Prompt injection via documents | Flagged at upload (approval needs a comment); random-tag untrusted blocks; structured output validated; citation and figure checks; agent action targets come from case data, not LLM text (tested with an injected description) | P5 / P6 (done) |
| PII sent to external LLMs | Mandatory masking before any non-local provider call; keys referenced by env-var name only | P4 (done) |
| Autonomous harmful actions | Agents have no EXECUTE; proposals are PENDING approval requests; a different human decides (four-eyes) and execution is simulated through the policy engine (tested) | P6 / P8 (done) |
| Duplicate action execution | Atomic `PENDING → decided` and `APPROVED → EXECUTED` updates; unique `idempotency_key` for agent proposals (tested) | P8 (done) |
| Unauthorised document retrieval | Role flags filter in Chroma, then every hit re-checked against the database (approved, current, allowed roles) | P5 (done) |

## 6. Container readiness (no Docker in this phase)

The code avoids anything that would block containerisation later:

- All configuration from environment variables (`app/config.py`); `.env` only for local dev.
- All persistent files under one `DATA_DIR` (a single volume later).
- `DATABASE_URL` switch; portable types (`UTCDateTime`, non-native enums, `Numeric`), deterministic
  constraint names, Alembic batch mode for SQLite.
- UI reaches the API through `API_BASE_URL`; no hardcoded hosts.
- `/health` (liveness) and `/health/ready` (database, schema, model, knowledge, LLM) for container probes.
- Graceful restarts: interrupted agent runs are marked FAILED at startup; token rows are cleaned up.
- One API process is assumed for agent runs; `RATE_LIMIT_STORE=database` and `TRUSTED_PROXIES`
  prepare for several processes behind a proxy.
- Migrations and seeding are explicit CLI commands, not import-time side effects.
- Logs go to stdout as JSON.

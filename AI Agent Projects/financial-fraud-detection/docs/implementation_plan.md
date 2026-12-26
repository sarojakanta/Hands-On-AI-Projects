# Implementation Plan

Each phase ends with passing tests, a change report and a review gate before the next one starts.

| Phase | Scope | Key outputs | Status |
|---|---|---|---|
| 1 Foundation | Structure, config, FastAPI, Streamlit, SQLAlchemy models, Alembic, synthetic data | 21 tables, initial migration, seeded DB, read API, 2 dashboard pages, 62 tests | Done |
| 2 Auth and security | OAuth2/JWT, Argon2, refresh + revocation, RBAC, lockout, rate limiting, audit log, Policy Enforcement Engine | `auth/`, `security/`, migration 0002, protected routers, user admin API, Streamlit login and Users page, 184 tests total | Done |
| 3 Fraud detection | Ingestion endpoint, deterministic rules, behaviour baselines, scikit-learn/XGBoost scoring, explainable 0-100 score, alerts | `ml/`, migration 0003, risk/alert/ingestion/behaviour services, 13 endpoints, Fraud Alerts page, evaluation on a customer holdout, 285 tests total | Done |
| 4 LLM integration | Provider-neutral manager, Ollama/Claude/OpenAI/Groq/mock, per-agent config, timeouts, retries, fallback, PII masking | `llm/`, migration 0004, 13 admin endpoints, LLM Settings page, LangChain bridge, opt-in live tests against Ollama, 384 automated + 3 live tests | Done |
| 5 RAG | Upload, validation, extraction (PDF/DOCX/TXT/MD), chunking, embeddings, ChromaDB, role filters, citations, versions, approval | `rag/`, migration 0005, 14 knowledge endpoints, Knowledge Base page, 8 sample documents, re-index CLI, figures check on answers | Done |
| 6 Multi-agent | LangGraph supervisor, 8 agents, shared state, execution tracking, retries, limits | `orchestration/`, `agents/`, one-hop SQL relationship provider, migration 0006, 7 endpoints, Investigations page, `investigate` CLI, LLM guards for small local models, measured live Ollama runs, 484 tests total | Done |
| 7 Knowledge graph | NetworkX graph, shared device/IP/beneficiary detection, mule rings | `knowledge_graph/` (builder, loader, analysis, cached service) replacing the one-hop provider, 5 graph endpoints, Network Analysis page and investigation network view, measured on the real data (7 of 7 active mules, 0 false members), no migration, 499 tests total | Done |
| 8 Dashboard + HITL | Investigation workspace, agent monitoring, approval queue, audit history, settings | `services/approval_service.py`, migration 0007, 9 endpoints (approvals, requests, closure, history, audit), Approval Queue, Audit Log and Risk Settings pages, four-eyes rule, simulated execution through the policy engine, end-to-end check on a copy of the real data, 511 tests total | Done |
| 9 Hardening | Security/e2e tests, docs, performance and reliability checks | Route-inventory security suite, body limit, CSP/HSTS headers, trusted proxies, shared login limits (migration 0008), token cleanup, startup recovery, readiness check, `backup-db`, SQLite busy timeout, exact RAG ranking fix, end-to-end test, `pip-audit`, benchmark on the real data, operations/performance/user guides, 535 tests total | **Done, awaiting review** |

## Dependencies between phases

```mermaid
flowchart LR
    P1 --> P2 --> P3
    P2 --> P4 --> P5
    P3 --> P6
    P5 --> P6
    P7 --> P6
    P1 --> P7
    P6 --> P8 --> P9
```

Phase 7 (knowledge graph) only needs Phase 1 data. Phase 6 shipped a one-hop SQL relationship
provider for the Knowledge Graph agent; Phase 7 replaced it with the NetworkX graph behind the same tool.

## Documentation schedule

Docs are written when their subject exists, so they describe tested behaviour:

| Document | Phase |
|---|---|
| README.md, architecture.md, database_design.md, setup_guide.md, testing_guide.md, api_documentation.md | 1 (updated every phase) |
| authentication.md, security_architecture.md | 2 |
| rag_architecture.md | 5 |
| agent_workflows.md | 6 |
| knowledge_graph.md | 7 |
| approval_workflow.md | 8 |
| operations.md, performance.md, user_guide.md | 9 |

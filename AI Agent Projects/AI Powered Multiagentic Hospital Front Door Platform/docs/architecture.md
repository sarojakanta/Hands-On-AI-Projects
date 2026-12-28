# Architecture

## Layers

```mermaid
flowchart TB
  subgraph L1[Layer 1: Patient interaction]
    PP[Patient Portal: Streamlit]
    SP[Staff Portal: Streamlit]
  end
  subgraph L2[Layer 2: Backend: FastAPI]
    API[/api/v1 routers/]
    DEP[Session + staff auth, rate limit, validation, error envelope]
  end
  subgraph L3[Layer 3: Agent orchestration: LangGraph]
    GUARD[guard] --> SUP[supervisor]
    SUP --> AG[6 agents]
    AG --> FIN[finalize: output validation]
  end
  subgraph L4[Layer 4: Integration: MCP]
    MC[MCP client + capability tokens]
    MS[6 MCP servers: stdio subprocesses]
  end
  subgraph L5[Layer 5: Business + data]
    SVC[Services: authorization, business rules]
    REPO[Repositories]
    DB[(SQLite)]
    VDB[(ChromaDB)]
  end
  PP & SP -->|HTTP JSON| API --> DEP --> GUARD
  AG -->|AgentTools| MC -->|MCP JSON-RPC over stdio| MS --> SVC --> REPO --> DB
  MS --> VDB
  API -->|REST endpoints that need no agent| SVC
```

Rules that keep the layers honest:

* Streamlit only renders API responses and turns clicks into API calls.
* Agents never import repositories or open DB sessions; everything goes through MCP tools.
* MCP servers are thin: they authenticate the capability token, check tool permissions and call services.
* Services enforce authorization (patient ownership, staff RBAC, approval validity) for every caller, whether REST or MCP.

## Chat turn data flow

```mermaid
sequenceDiagram
  participant U as Patient (Streamlit)
  participant A as FastAPI /chat
  participant O as Orchestrator
  participant G as LangGraph
  participant T as ToolGateway
  participant M as MCP server
  participant S as Service/DB
  U->>A: POST /chat {message | action} + session token
  A->>A: validate session, rate limit, clean input
  A->>O: handle(session_id, message, action)
  O->>S: load conversation (must belong to session), store masked user message
  O->>G: ainvoke(state)
  G->>G: guard (emergency / injection / medical / records)
  G->>G: supervisor (action → workflow stage → rules → LLM)
  G->>T: agent calls tool
  T->>T: principal from server-side session (never from user/LLM)
  T->>M: call_tool(args + short-lived token bound to tool)
  M->>M: verify token, tool permission matrix
  M->>S: business logic + authorization + audit
  S-->>M: result / structured error
  M-->>G: {"ok": ..., "data" | "error"}
  G->>G: finalize (output validation)
  O->>S: persist workflow state + masked assistant message
  A-->>U: reply, ui widgets, sources, verification, approval, trace
```

## Human-in-the-loop resume

```mermaid
sequenceDiagram
  participant P as Patient
  participant AG as Appointment agent
  participant E as Escalation MCP
  participant DB as SQLite
  participant ST as Staff portal
  participant O as Orchestrator
  P->>AG: cancel (appointment < 24 h away)
  AG->>DB: cancel_appointment → APPROVAL_REQUIRED
  AG->>E: create_approval_request (validated: own appointment, still active)
  E->>DB: human_approvals (pending)
  ST->>O: POST /approvals/{id}/decision
  O->>E: submit_human_review (staff token, RBAC per approval type)
  O->>O: resume_approval: graph run with action approval_resolved + SystemGrant
  O->>DB: cancel_appointment(approval_id) — approval consumed atomically, single use
  O->>DB: message posted into the patient's conversation, SMS sent, audit
```

## Data model (main tables)

```mermaid
erDiagram
  departments ||--o{ doctor_specializations : has
  departments ||--o{ doctors : employs
  doctors ||--o{ appointment_slots : offers
  patients ||--o{ appointments : books
  appointment_slots ||--o{ appointments : "≤1 active (partial unique index)"
  patients ||--o{ contact_verifications : "OTP (HMAC only)"
  user_sessions ||--o{ conversations : owns
  conversations ||--o{ conversation_messages : contains
  insurance_providers ||--o{ insurance_required_documents : requires
  patients ||--o{ insurance_verification_requests : "member id: last4 + HMAC"
  human_approvals }o--|| hospital_staff : "decided by"
  support_tickets }o--o| hospital_staff : "assigned to"
  patients ||--o{ notifications : receives
  patients ||--o{ consent_records : gives
  audit_logs
```

Double booking is prevented by (1) an atomic compare-and-set on `appointment_slots.status`, (2) the partial unique
index `uq_active_appointment_slot` (one held/confirmed appointment per slot) and (3) per-patient duplicate and
overlap checks. `tests/integration/test_mcp.py::test_concurrent_booking_of_one_slot_has_single_winner` races two
patients for one slot through MCP.

## Processes

`uvicorn app.main:app` starts the API. Its lifespan runs Alembic migrations and seeds an empty database, then spawns
the six MCP servers with `python -m app.mcp.servers.<name>_server` (stdio transport) and discovers their tools with
`tools/list`. Server stderr goes to `data/logs/mcp-<name>.log`. SQLite runs in WAL mode so the processes can share
the database file.

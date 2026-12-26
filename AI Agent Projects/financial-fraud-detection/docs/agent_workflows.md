# Agent Workflows (Phase 6)

A fraud alert is investigated by nine agents coordinated by a LangGraph state graph. Agents only
**read** data and **prepare** recommendations. Restrictive actions (freeze a transaction, block a
card, payee or account) become `PENDING` approval requests for a human; nothing is executed.

Code: `agents/` (agents, schemas, tools, scenario helpers), `orchestration/` (graph, run context),
`knowledge_graph/service.py`, `services/investigation_service.py`, `api/routes/investigations.py`,
`dashboards/views/investigations.py`.

## 1. Graph

The supervisor is deterministic: it walks a fixed plan and skips agents whose preconditions fail.
An LLM router was rejected because its choices are unpredictable and hard to audit.

```mermaid
flowchart TD
    S([start]) --> SUP{supervisor}
    SUP -->|next in plan| TA[transaction_analysis<br/>LLM]
    TA --> SUP
    SUP --> CB[customer_behaviour<br/>LLM]
    CB --> SUP
    SUP --> FR[fraud_risk<br/>deterministic]
    FR --> SUP
    SUP --> KG[knowledge_graph<br/>deterministic]
    KG --> SUP
    SUP --> INV[investigation<br/>LLM + RAG]
    INV --> SUP
    SUP --> COMP[compliance<br/>LLM + RAG, only if triggered]
    COMP --> SUP
    SUP --> REP[reporting<br/>LLM]
    REP --> SUP
    SUP --> AP[action_proposal<br/>deterministic]
    AP --> SUP
    SUP -->|plan done, deadline or step limit| E([finalize])
```

| Agent | LLM | What it does |
|---|---|---|
| supervisor | no | Loads the case (transaction, customer, payee, risk) through the policy engine; routes |
| transaction_analysis | yes | Rule observations plus the 24 h before the transaction; LLM explains what is unusual |
| customer_behaviour | yes | Deviations from the customer's profile (amount vs median, new country/device, night, logins) |
| fraud_risk | no | Re-uses the risk engine score and factors; the LLM never produces scores |
| knowledge_graph | no | NetworkX graph: shared device/IP/payee, time-ordered money paths, pass-through, mule-ring membership ([knowledge_graph.md](knowledge_graph.md)) |
| investigation | yes | Correlates findings with policy sources (RAG), picks a scenario, next steps, suggested actions |
| compliance | yes | Runs only when risk is HIGH/CRITICAL, amount ≥ `COMPLIANCE_AMOUNT_THRESHOLD`, suspicious links, suspected mule, or KYC not VERIFIED; checks against AML/KYC/compliance sources |
| reporting | yes | Report: executive summary, findings, timeline, recommendations, warnings, disclaimer |
| action_proposal | no | Turns recommendations into `PENDING` approval requests |

## 2. Run sequence

```mermaid
sequenceDiagram
    actor A as Analyst
    participant API
    participant BG as Background task
    participant G as LangGraph
    participant PE as Policy engine
    participant LLM as LLM manager
    A->>API: POST /investigations {alert_id}
    API->>API: reserve run slot (429 if full), create/reuse case, run_status=RUNNING
    API-->>A: 202 {id, case_number}
    API->>BG: execute(investigation_id, user)
    loop each agent in plan
        BG->>G: supervisor picks next agent
        G->>PE: tool call as the analyst (audited)
        G->>LLM: structured request (agent scope)
        G->>G: AgentExecution row committed (progress)
    end
    BG->>BG: finalize: report, evidence, approvals, run_status
    A->>API: GET /investigations/{id} (poll)
```

## 3. Limits and failure handling

| Setting | Default | Effect |
|---|---|---|
| `AGENT_MAX_ATTEMPTS` | 2 | An agent that raises is retried once; policy denials are not retried |
| `AGENT_MAX_STEPS` | 40 | LangGraph recursion limit; reaching it ends the run as `FAILED` |
| `INVESTIGATION_DEADLINE_SECONDS` | 1800 | Whole run; when exceeded, remaining agents are skipped ("Investigation deadline reached") and the run is `PARTIAL` if no report was produced |
| `MAX_CONCURRENT_INVESTIGATIONS` | 2 | Further starts get HTTP 429 |
| `MAX_PROPOSED_ACTIONS` | 4 | Upper bound on approval requests per run |
| `COMPLIANCE_AMOUNT_THRESHOLD` | 10000 | One of the compliance triggers |

* **LLM failure degrades, it does not fail the run.** If every provider fails, the agent keeps its
  deterministic findings and adds a warning. A fallback to the mock LLM is labelled
  ("used the mock LLM; its narrative is placeholder text").
* **Fallback time is reserved.** The LLM manager keeps 20 s of each call's deadline for every
  fallback target, and a local model that times out goes straight to the fallback (retrying the
  same prompt on the same slow CPU would time out again).
* **Context window.** Ollama runs with `num_ctx` 4096. Prompts are sized to fit (compact JSON,
  ≈5,500 characters of user content, bounded untrusted blocks); a prompt that would not fit is
  refused instead of being silently truncated by the server.
* **Stale runs.** A `RUNNING` run older than the deadline + 120 s may be started again.
* **Runs are numbered.** Re-running keeps earlier `AgentExecution` rows; evidence and approvals are
  not duplicated.

## 4. Guardrails around the LLM

| Guard | Why |
|---|---|
| Output schemas (`agents/schemas.py`) validated by Pydantic, one repair turn | Malformed JSON never reaches the report |
| Placeholder templates (`<one or two sentences>`, `A|B`) instead of example text; replies that repeat the template are rejected | llama3.1 8B copied concrete example text verbatim ("High-risk transfer consistent with account takeover." on a mule case) |
| Rule-based scenario hint (`agents/scenarios.py`) stated in the task; the report shows both the AI and the rule-based scenario and warns when they differ | The 8B model chose NEW_BENEFICIARY for 3 failed logins + new device + new foreign payee |
| "Missing information" items that were in the facts are removed (warning) | The model listed login history as missing although it was provided |
| Compliance concerns need a valid `[S#]` source and must not rest on unknown facts or satisfied conditions; others move to `unverified_concerns` | The model invented "involves a bank employee (unknown)" and listed "KYC status is VERIFIED" as a concern |
| Escalation is set to required when money mule activity is suspected and a source requires escalating suspected laundering (warning) | The model said "not required" despite that policy |
| Citations of random block tags are mapped back to `S<n>`; figures not in facts or sources are flagged | The model cited `[9f7597b92105]` instead of `[S2]` |
| Repeated summaries are flagged | Later agents copied the first agent's summary |
| Action targets come from the case data; the LLM only suggests action types. Nothing below HIGH risk; idempotency key `sha256(investigation:action:target)` | A prompt-injected description cannot redirect a block to another account |
| PII (including the customer name) masked before non-local providers | Unchanged from Phase 4 |

## 5. API, CLI and dashboard

* API: `POST /api/v1/investigations`, `POST /investigations/{id}/rerun`, `GET /investigations`,
  `GET /investigations/{id}`, `POST /investigations/{id}/notes`, `PUT /investigations/{id}/assignee`,
  `GET /api/v1/agents/executions`. Details in [api_documentation.md](api_documentation.md).
* CLI (synchronous, attributed to a user):
  `python -m app.cli investigate --alert <alert-id> --as-user analyst`
* Dashboard: **Investigations** page (list, progress, report, timeline, evidence, agent runs,
  approvals, notes, assignment, re-run, agent monitoring) and a **Start investigation** button on
  Fraud Alerts.

## 6. Performance on a laptop CPU (measured)

Hardware: Ryzen 5 7520U, 15.2 GB RAM, no GPU; Ollama `llama3.1:latest` (8B), 100% CPU, `num_ctx` 4096.

| Run | Time | Notes |
|---|---|---|
| Account takeover, before prompt fixes | 1,267 s | 3 of 5 LLM agents timed out (180 s) and fell back to mock |
| Account takeover, after prompt fixes, Ollama otherwise idle | 719 s | All 5 LLM calls succeeded first try (90-210 s each); AI chose NEW_BENEFICIARY |
| Account takeover, with the rule-based hypothesis in the task | 972 s | All 5 first try (90-285 s each); AI chose ACCOUNT_TAKEOVER, escalation required |
| Money mule, Ollama otherwise idle | 913 s | All 6 calls first try; correct scenario and payee block proposed |
| Same cases while another app used `qwen3:8b` on the same Ollama | 1,600-2,700 s | Model swapping: one call waited 340 s before its first token |

A single LLM call is ~1,300-1,800 prompt tokens read in ~2 minutes and ~150-270 output tokens
written at about 2 tokens/s. With mock LLM (tests) a full run takes under 10 s.

**Development timeouts.** For slow hardware, `.env` can override the database timeouts without
changing them: `LLM_TIMEOUT_OVERRIDE_SECONDS` (per call) and `LLM_DEADLINE_OVERRIDE_SECONDS`
(per agent call, including fallback). Remove them to return to the values in LLM Settings
(Ollama: 270 s per call, 300 s per agent). Avoid sharing Ollama with another app that uses a
different model, or use the same model in both.

## 7. Known limitations

* An 8B local model gives usable but shallow narratives; the deterministic findings, scores and
  guards above are the reliable part. A larger or hosted model can be chosen per agent in LLM Settings.
* Proposed actions are decided by a human in the Approval Queue ([approval_workflow.md](approval_workflow.md)).

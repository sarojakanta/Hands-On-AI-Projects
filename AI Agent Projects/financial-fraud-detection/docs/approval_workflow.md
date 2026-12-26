# Human Approval Workflow (Phase 8)

Agents and analysts can only **request** restrictive actions. A human decides each request, and only
then does the platform carry it out. All effects are **simulated**: they change status fields in
this POC's synthetic database, and no banking system is ever called.

Code: `services/approval_service.py`, `api/routes/approvals.py`, `security/policy_engine.py`
(EXECUTE tools), `dashboards/views/approvals.py`, `audit_log.py`, `risk_settings.py`.

## 1. States

```mermaid
stateDiagram-v2
    [*] --> PENDING: agent or analyst requests (PREPARE)
    PENDING --> REJECTED: decide REJECT + comment
    PENDING --> APPROVED: decide APPROVE + comment
    APPROVED --> EXECUTED: simulated effect via policy engine (EXECUTE)
    APPROVED --> APPROVED: execution failed (execution_error), retry
    REJECTED --> [*]
    EXECUTED --> [*]
```

| Action | Target (always taken from the alerted transaction) | Simulated effect |
|---|---|---|
| `FREEZE_TRANSACTION` | the transaction | `transactions.status = FROZEN` |
| `BLOCK_CARD` | its card | `cards.status = BLOCKED` |
| `BLOCK_BENEFICIARY` | its payee | `beneficiaries.is_blocked = true` |
| `BLOCK_ACCOUNT` | its account | `accounts.status = FROZEN` |
| `CLOSE_INVESTIGATION` | the investigation | `CLOSED` with outcome; alert `CONFIRMED_FRAUD` or `DISMISSED` |

The result (`before`/`after` values, time, `simulated: true`) is stored on the request.

## 2. Rules

| Rule | How it is enforced |
|---|---|
| Nothing runs without a human decision | Agents hold PREPARE tools only; the engine refuses EXECUTE tools for agents and requires an APPROVED request for the same action and target |
| **Four-eyes** (`APPROVAL_FOUR_EYES=true`) | The decider must not be `requested_by_user_id`: the analyst who proposed it, or who started the agent run that proposed it. 403 otherwise; the queue shows the reason instead of the buttons |
| Never twice | Deciding is an atomic `PENDING → APPROVED/REJECTED` update (a second decision gets 409). Executing atomically claims `APPROVED → EXECUTED` inside the engine; a repeat gets 409 |
| Decisions survive execution failures | The decision is committed first; execution runs in its own transaction. On failure the claim is rolled back, the request stays APPROVED with `execution_error` and can be retried (`POST /approvals/{id}/execute`) |
| Every decision is explained | A comment (5+ characters) is required to approve or reject |
| No duplicates | The same action and target cannot be requested again while one is open or after it ran; it can be requested again after a rejection |
| Closing needs a clean case | A close request is refused while other requests are open, and re-checked at execution; it needs a second person like any other request |
| Closed is closed | No re-runs and no new requests on a CLOSED investigation |
| Visibility | Queue: `approvals:read` (analysts, admins). Deciding: `approvals:decide`. Requesting: `investigations:recommend` (investigators only on assigned cases) |

The investigation moves to `AWAITING_APPROVAL` when something is requested and back to
`IN_PROGRESS` when nothing is waiting for a decision.

## 3. Audit

Every step is recorded: `APPROVAL_REQUESTED` (actor `AGENT` or `USER`), `POLICY_DECISION`,
`APPROVAL_DECIDED`, `TOOL_EXECUTED`, `ACTION_EXECUTED` or `ACTION_EXECUTION_FAILED`,
`ALERT_STATUS_CHANGED`, `INVESTIGATION_CLOSED`. The investigation's **History** tab
(`GET /investigations/{id}/history`) shows its lifecycle; the **Audit Log** page
(`GET /audit`, `audit:read`, ADMIN) shows everything with filters and CSV export. Comments are
stored on the request; the audit row keeps only the comment length.

## 4. Dashboard

* **Approval Queue**: requests by status; detail with case summary, risk, AI scenario, the target's
  current state, justification, decision and simulated effect; approve/reject form; retry button.
* **Investigations → Approvals tab**: request an action or request closure (outcome
  `CONFIRMED_FRAUD` or `FALSE_POSITIVE`) with a justification.
* **Investigations → History tab**, **Audit Log** page.
* **Risk Settings** (`rules:manage`): category thresholds, alert threshold, blend weights, rules
  floor, rules on/off and points. Each save is a new version with a comment; "Re-score all" applies it
  to existing transactions (`ml:manage`).

## 5. Verified on a copy of the real data

The money-mule case `TXN-00019666`, mock LLM:

1. The analyst started the run: it completed in 4.2 s and requested a transaction freeze.
2. The analyst tried to approve it: 403 (four-eyes).
3. The admin approved it: EXECUTED, transaction `FLAGGED → FROZEN`.
4. The analyst requested closure as `CONFIRMED_FRAUD`; the admin approved it. The investigation ended
   `CLOSED`, the alert `CONFIRMED_FRAUD`, and the history listed every step.

With the default demo users, sign in as `analyst` to start and request, and as `admin` to approve.

## 6. Limits

* There is no "undo" (unblock or unfreeze) action yet, and requests do not expire.
* Exception to four-eyes: when a customer answers "No, it wasn't me" in the simulated confirmation
  (see [user_guide.md](user_guide.md)), the freeze and card/payee block are created already
  `APPROVED` with `requested_by = customer:<id>` and no deciding user, and executed at once through the
  same EXECUTE tools by the system actor `system:customer-confirmation`.
* A one-person team cannot use four-eyes; set `APPROVAL_FOUR_EYES=false` (development only).

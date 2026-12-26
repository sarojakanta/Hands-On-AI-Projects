# User Guide

The dashboard shows only the pages your role allows; the API enforces the same permissions. All data
is synthetic and no action reaches a real bank.

## Roles at a glance

| Task | ADMIN | FRAUD_ANALYST | INVESTIGATOR | READ_ONLY |
|---|---|---|---|---|
| Overview dashboard | ✅ | ✅ | ✅ | ✅ |
| Transactions, Fraud Alerts, Network Analysis | ✅ | ✅ | | |
| Triage alerts, start AI investigations | ✅ | ✅ | | |
| Investigations | all | all | assigned only | |
| Request actions or closure, add notes | ✅ | ✅ | assigned only | |
| Approval Queue (decide) | ✅ | ✅ | | |
| Knowledge Base (search, ask) | ✅ | ✅ | ✅ | |
| Upload or approve documents, Risk Settings, LLM Settings, Users, Audit Log | ✅ | | | |

## Fraud analyst: a case from alert to closure

1. **Fraud Alerts:** pick an alert. "Why it was flagged" lists every rule and model factor with its
   points; the score is deterministic.
2. Press **Start investigation**. The agents run in the background (seconds with the mock LLM,
   12-16 minutes with Ollama on a laptop CPU).
3. **Investigations:** open the case and press **Refresh** to follow progress.
   * **Report:** AI summary (a draft), the AI scenario next to the rule-based scenario (a warning
     shows if they differ), key findings, next steps, warnings.
   * **Timeline, Evidence** (including the entity network), **Agents** (each agent's status,
     model and time).
4. **Network Analysis** (optional): shared devices, IPs and payees, money paths and suspected mule
   rings for the customer or transaction.
5. **Approvals tab:** agents may already have requested a freeze or block. You can request another
   action yourself; the target always comes from the alerted transaction.
6. Another analyst or admin decides it in the **Approval Queue** (you cannot approve what you
   requested or what your own agent run proposed). Approving executes a **simulated** action.
7. When nothing is waiting, **Request closure** with an outcome (confirmed fraud or false positive)
   and a conclusion. A second person approves it; the alert status follows the outcome.
8. **History tab:** every step with who did it and when.

## Approver (Approval Queue)

Open a request to see the case summary, risk, AI scenario, the target's current state and the
justification. Write a comment (required) and **Approve and execute** or **Reject**. If an approved
action fails to execute, the error is shown and **Retry execution** runs it once it can succeed;
it never runs twice.

## Customer Confirmations (Simulation)

New transactions scoring CRITICAL are put on **HELD** when they arrive, and the customer gets a
simulated "Was this you?" message (in-app simulator only; nothing is sent).

* **Held payments** tab (analysts, admins): every held payment and what happened to it. For one the
  customer has not answered (or that expired after 15 minutes), write a comment and press
  **Release payment** (status `FLAGGED`) or **Keep on hold**.
* **Customer inbox (simulator)** tab (admin): answer as the customer.
  * **Yes, it was me:** released (`FLAGGED`), alert `DISMISSED`.
  * **No, it wasn't me:** transaction `FROZEN`, card `BLOCKED` (or payee blocked for transfers), a
    case is opened with a note, and the alert becomes `UNDER_INVESTIGATION`. The customer's answer
    authorises these two actions, so they skip the four-eyes queue; they appear in the Approval Queue
    as `EXECUTED`, requested by `customer:<id>`.
* With a case already open on a held payment:
  * **Yes** releases the payment but leaves the alert to the analyst, and adds a note to the case.
  * Closing the case as **false positive** releases the hold; **confirmed fraud** keeps it.
  * The case page and the Approval Queue show the confirmation state ("Waiting for the customer",
    "Customer: it was me", ...). While the customer can still answer, consider waiting before
    approving a freeze.
* Older CRITICAL alerts: `python -m app.cli hold-critical --expiry-minutes 1440` holds them and sends
  the message (skips alerts that already have a case or were decided).
* Each message can be answered once. Every step is in the Audit Log (`TRANSACTION_HELD`,
  `CUSTOMER_CONFIRMED_GENUINE`, `CUSTOMER_REPORTED_FRAUD`, `CHALLENGE_EXPIRED`, `HOLD_RELEASED`,
  `HOLD_KEPT`).
* `.env`: `AUTO_HOLD_MIN_CATEGORY=CRITICAL` (or `HIGH`, `OFF`), `CHALLENGE_EXPIRY_MINUTES=15`. The
  simulator is switched off in production.

## Investigator

You see only cases assigned to you (an analyst or admin assigns them on the investigation page). You
can read the report and evidence, add notes, and request actions or closure for your cases.

## Administrator

* **Users & Roles:** create users, change roles (takes effect at once), unlock, reset passwords,
  revoke sessions.
* **Knowledge Base:** upload PDF, DOCX, TXT or Markdown policies; a draft is searchable only after
  approval. Flagged documents (instruction-like text) need an approval comment.
* **Risk Settings:** thresholds, alert threshold, blend weights, rules on/off and points. Each save
  is a new version; press **Re-score all transactions now** to apply it.
* **LLM Settings:** providers, keys (by environment variable name), models per agent, test connection.
* **Audit Log:** filter by action, outcome, entity or actor; download as CSV.

## Simulating fraud (admin)

Use the sign-in block and `Send-Txn` function from the README (section 7). Each command adds a
made-up transaction to the generated customer `CUST-000003`; results below were measured on a copy of
the data. Scoring uses the customer's recent history, so run one scenario per customer, or expect
later results to differ.

**Card testing: 7 quick online purchases at a high-risk shop from an unknown device**
```powershell
0..6 | ForEach-Object { Send-Txn @{customer_id="CUST-000003"; account_id="ACC-000003-1"; card_id="CARD-000003-D";
  merchant_id="MER-00011"; transaction_type="ONLINE_PURCHASE"; channel="ONLINE"; amount="180.00";
  occurred_at=$now.AddMinutes(-8 + $_).ToString("o"); country="DE"; city="Berlin";
  device_id="DEV-SIM-ATTACKER"; ip_address="203.0.113.77"} }
```
The first scores about 60 (new device, high-risk merchant); from the 4th on each scores 50 with
*high velocity* and *repeated merchant*.

**Large night transfer from a new laptop**
```powershell
Send-Txn @{customer_id="CUST-000003"; account_id="ACC-000003-1"; beneficiary_id="BEN-000009"; transaction_type="TRANSFER";
  channel="ONLINE"; amount="8500.00"; occurred_at=$now.Date.AddDays(-1).AddHours(2).AddMinutes(40).ToString("o");
  country="DE"; city="Berlin"; device_id="DEV-SIM-NEW-LAPTOP"; ip_address="198.51.100.23"}
```
Scores about 75 (HIGH): about 15 times the customer's usual transfer, at night, from a new device.

**CRITICAL, held for customer confirmation: Berlin, then a big purchase in Singapore from an unknown device**
```powershell
$c = @{customer_id="CUST-000005"; account_id="ACC-000005-1"; card_id="CARD-000005-D"; transaction_type="CARD_PURCHASE"; channel="POS"}
Send-Txn ($c + @{merchant_id="MER-00055"; amount="45.00"; occurred_at=$now.AddMinutes(-30).ToString("o"); country="DE";
  city="Berlin"; latitude=52.52; longitude=13.40})
Send-Txn ($c + @{merchant_id="MER-00011"; amount="2400.00"; occurred_at=$now.AddMinutes(-10).ToString("o"); country="SG";
  city="Singapore"; latitude=1.35; longitude=103.82; device_id="DEV-SIM-ATTACKER"; ip_address="203.0.113.77"})
```
The second scores about 82 (CRITICAL) and is `HELD`. Answer it in **Customer Confirmations
(Simulation) → Customer inbox (simulator)**.

## Good to know

* AI text is a draft. Scores, rule hits, graph findings and the checks listed under "Warnings" are
  the reliable parts.
* "Used the mock LLM" in a report means Ollama did not answer in time; re-run the agents later.
* Access tokens last 15 minutes and the dashboard refreshes them automatically (a sign-in lasts up to
  7 days). After 5 wrong passwords an account is locked for 15 minutes.

# Knowledge Graph (Phase 7)

An in-memory NetworkX graph of customers, accounts, cards, devices, IP addresses and payees. It is used
by the Knowledge Graph agent, the `/api/v1/graph` endpoints and the **Network Analysis** page.

Code: `knowledge_graph/builder.py` (graph), `loader.py` (database rows), `analysis.py` (queries and
ring rule), `service.py` (cache and agent output), `api/routes/graph.py`, `dashboards/views/network.py`.

## 1. Model

```mermaid
flowchart LR
    C[CUSTOMER] -->|OWNS| A[ACCOUNT]
    C -->|HAS_CARD| K[CARD]
    C -->|USES_DEVICE| D[DEVICE]
    C -->|USES_IP| I[IP]
    C -->|SAVED_PAYEE| P[PAYEE external account]
    C -->|SAVED_PAYEE| A2[ACCOUNT at this bank]
    A -->|PAYS| P
    A -->|PAYS| A2
```

* Every edge keeps its events (time, amount, reference), so queries can use `as_of` and money can be
  followed in time order.
* Merchants are left out: a popular shop links thousands of unrelated customers.
* **No labels.** The loader selects explicit columns only; fraud labels, `fraud_pattern`,
  `is_synthetic_mule` and customer names are never read (a test checks the compiled SQL). Results
  contain ids only.
* The graph is rebuilt when a cheap fingerprint of the tables changes (row counts and latest
  timestamps), for example after ingestion. One cached graph per database is shared by API requests
  and agent runs; building is serialised by a lock.

## 2. What it detects

| Finding (`suspicious[].type`) | Meaning |
|---|---|
| `shared_device`, `shared_ip` | The transaction's device or IP is used by other customers |
| `shared_collector` | The external payee is paid or saved by 2+ other customers |
| `many_payers_to_internal_account` | The receiving account at this bank gets money from 3+ customers |
| `many_inbound_payers` | The customer's own accounts receive money from 3+ other customers |
| `funds_to_external_payee` | After this payment into an account at this bank, the money moved on to an external payee within the flow window |
| `funds_received_then_sent` | In the flow window before this outgoing payment, the account received at least half the amount from other customers (pass-through) |
| `mule_ring` | The customer is a member of a suspected ring (`role: member`), or the money went to one (`role: payer`, a possible victim) |

**Money paths** follow `PAYS` edges in time order: a hop only counts payments made after a payment
of the previous hop and within `GRAPH_FLOW_WINDOW_HOURS` (72) of it. Without this, ordinary
transfers made months apart were chained together (seen on the real data in development).

### Ring rule

Customers are linked when they use the same DEVICE or IP (strong links) or saved/paid the same
external PAYEE (weak link). An attribute shared by more than `GRAPH_HUB_MAX_CUSTOMERS` (25)
customers, such as a café's public IP or a large biller, is a hub and links nobody. A connected
group is a ring when:

* (a) it has a strong link **and** (3+ members, a common collector payee, or 2+ outside payers), or
* (b) it pays a common collector, receives money from 2+ outside customers and forwards at least half
  of that inflow.

Two people sharing a laptop are therefore not a ring, and neither are five customers paying the same
biller. The score (0-100) adds points for each link type, a collector, outside payers, pass-through
and size, and each ring lists its reasons. A ring is a lead for investigation, not a finding.

## 3. Results on the synthetic data (seed 42, measured)

| Measure | Result |
|---|---|
| Graph | 1,941 nodes, 2,519 edges (from 24,878 transactions and 8,710 logins) |
| Build | 0.85 s; build + ring detection 1.2 s; one transaction query 0.07 s |
| Rings | 2 rings (4 and 3 members), both score 100 |
| Ring members vs synthetic mules | 7 of 8 mules found, 0 other customers. The 8th mule never received or sent mule money, so no data method could find it |
| Payers listed | 11: 10 victims and 1 ordinary customer who regularly pays a mule (listed as a payer, not a member) |
| All 141 alerts | All 30 money-mule alerts get `mule_ring`; the 111 other alerts (account takeover, rapid repeated, unusual location, card, new payee, transfer) get no network flag |

The synthetic data gives every legitimate customer their own device and IP, so it contains no
households or shared Wi-Fi. The household, biller and hub cases are covered by unit tests on
hand-made data instead.

## 4. Use

* Agent: the Knowledge Graph agent calls `graph.query` (policy-checked, audited) and gets
  `suspicious`, `paths`, `sources`, `ring` and a display subgraph (at most 60 nodes, stored in the
  GRAPH evidence row). Graph signals feed the rule-based scenario hint (`graph:ring` points to MONEY_MULE).
* API (`transactions:read`): `GET /api/v1/graph/stats`, `/rings?min_score`, `/rings/{ring_id}`,
  `/customers/{id}`, `/transactions/{id}`.
* Dashboard: **Network Analysis** (rings, customer network, transaction network) and an
  "Entity network" view in the investigation's Evidence tab. Drawn with `st.graphviz_chart`.

| Setting | Default | Effect |
|---|---|---|
| `GRAPH_MAX_HOPS` | 3 | Money path length |
| `GRAPH_FLOW_WINDOW_HOURS` | 72 | Max delay between chained payments |
| `GRAPH_RING_MIN_MEMBERS` | 3 | Group size that alone (with a strong link) makes a ring |
| `GRAPH_HUB_MAX_CUSTOMERS` | 25 | Attributes shared by more customers are hubs |
| `GRAPH_VIEW_MAX_NODES` | 120 | Display subgraph cap (60 in agent evidence) |

## 5. Limits

* In-memory and rebuilt whole when data changes: measured at about 2k nodes only. Larger data would
  need incremental updates or a graph database.
* Device and IP are the only strong links; phone, e-mail or address matching are not modelled.
* Ring detection is rule-based and tuned to the synthetic scenarios; thresholds are settings.

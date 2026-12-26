# Fraud Detection (Phase 3)

Deterministic rules, a supervised model and an anomaly detector are combined into one
explainable 0-100 risk score. No LLM takes part in scoring; a test scans `ml/` to enforce that.

## Pipeline

```mermaid
flowchart LR
    IN[POST /transactions<br/>or batch re-score] --> V[Validate<br/>ingestion rules]
    V --> H[Load point-in-time history<br/>repositories/risk.py]
    H --> FE[FeatureEngine<br/>ml/features.py]
    FE --> R[15 deterministic rules<br/>ml/rules.py]
    FE --> ML[XGBoost P fraud<br/>+ TreeSHAP]
    FE --> AN[IsolationForest<br/>anomaly 0..1]
    R --> S[RiskEngine blend<br/>ml/scoring.py]
    ML --> S
    AN --> S
    S --> P[(transactions.risk_*<br/>fraud_alerts)]
```

| Module | Responsibility |
|---|---|
| `ml/features.py` | 45 point-in-time features from one incremental engine used by both batch and single scoring |
| `ml/rules.py` | 15 rules; each returns a readable reason; points and parameters configurable |
| `ml/model.py` | Training, customer-grouped evaluation, artefact save/load with hash verification |
| `ml/scoring.py` | Blend, risk category, factor attribution |
| `ml/behaviour.py` | Customer behaviour profile (normal amounts, hours, places, devices, logins, recent change) |
| `ml/config.py` | Validated, versioned risk configuration |
| `services/risk_service.py` | Config versions, model registry, scoring, persistence, training |
| `services/ingestion_service.py` | Simulated ingestion: validation, insert, immediate scoring |
| `services/alert_service.py` | Alert queue and triage state machine |

## Features (point-in-time)

Features for a transaction use only events strictly before it: earlier transactions, ordered by
`(occurred_at, id)`, and login events up to the same instant. Groups:

- **Amount:** log amount, z-score against the customer's debit history, ratio to median (overall
  and per type), ratio to maximum. Neutral values apply when the customer has fewer than 5 prior
  transactions.
- **Velocity:** transactions in the last 1 h and 24 h, repeats at one merchant within 1 h, time
  since the previous transaction.
- **Time and place:** hour, night flag, the customer's night-time share, foreign location, new
  country or city, distance and implied speed since the last card-present transaction.
- **Payee:** age since it was added, first payment, foreign payee, payee holds an account here.
- **Merchant:** high-risk category, first use.
- **Access:** new device or IP (digital channels only), number of other customers seen on the
  same device, failed logins in the last hour.
- **Money movement:** funds received in the last 6 h, and the share of them sent straight out
  (pass-through, typical of money mules).
- One-hot encodings of transaction type and channel.

**Why one engine for both paths:** batch scoring replays all history in order; single scoring
replays only the customer's earlier transactions, other customers' earlier transactions on the
same device, and the customer's logins in the last hour. Both paths run the same code over the
same events, so their features match exactly. The integration test
`test_batch_and_single_scoring_use_identical_features` checks this for every labelled fraud case
plus a random sample. A manual run on the full dataset found 0 mismatches in 190 transactions.

**No label leakage:** the event types the engine consumes have no label fields. Ground truth
(`is_fraud_label`) is read only by training and evaluation code
(`RiskDataRepository.training_labels`).

## Rules

| Code | Fires when (defaults) | Points |
|---|---|---|
| R01_LARGE_VS_HISTORY | z-score ≥ 3 and ≥ 5× the customer's median (needs 5+ prior transactions) | 25 |
| R02_VERY_LARGE_AMOUNT | outgoing amount ≥ 10,000 | 15 |
| R03_VELOCITY | ≥ 5 earlier transactions in the last hour | 25 |
| R04_REPEATED_MERCHANT | ≥ 3 earlier payments to the same merchant within an hour | 15 |
| R05_NEW_BENEFICIARY_LARGE | payee added < 24 h ago and amount ≥ 3× median | 30 |
| R06_FOREIGN_NEW_BENEFICIARY | first payment to a foreign payee | 10 |
| R07_IMPOSSIBLE_TRAVEL | implied speed ≥ 900 km/h since the last card-present use | 35 |
| R08_NEW_COUNTRY | first transaction in a foreign country | 15 |
| R09_HIGH_RISK_MERCHANT | high-risk merchant category | 10 |
| R10_UNUSUAL_HOUR | 00:00-05:59 for a customer with ≤ 5% night activity | 10 |
| R11_FAILED_LOGINS | ≥ 3 failed logins in the previous hour | 25 |
| R12_NEW_DEVICE | digital transaction from a device unseen for this customer | 10 |
| R13_SHARED_DEVICE | device previously used by ≥ 1 other customer | 20 |
| R14_PASS_THROUGH | sends ≥ 50% of ≥ 500 received in the last 6 h | 30 |
| R15_LARGE_WITHDRAWAL | withdrawal ≥ 5× the usual withdrawal | 15 |

Rule score = min(100, sum of points).

## Score and categories

```
blend = 0.45 × rule_score + 0.45 × 100 × P(fraud) + 0.10 × 100 × anomaly
score = max(blend, rule_score)      # rules_floor (default on)
```

- **Rules floor:** the model can raise a score but cannot talk strong rule evidence out of an
  alert. Each assessment records its `basis` (`blend` or `rules`).
- **No trained model:** the score is the rule score.
- **Categories:** LOW < 30 ≤ MEDIUM < 60 ≤ HIGH < 80 ≤ CRITICAL. An alert is raised at a score of 50 or more.
- **Explanation:** every factor carries points, and the **points add up to the score**:
  - rule points are shared in proportion to each rule's points;
  - ML points are the model share split across the features that pushed the probability up (XGBoost TreeSHAP; top 5 plus "other");
  - anomaly points form one factor.

All weights, thresholds and per-rule points and parameters can be changed through
`PUT /api/v1/risk/config` (ADMIN). Each change creates a new, never-edited version, and every
alert stores the `config_version` and `model_version` that produced it.

## Model and evaluation

- **XGBoost** classifier: 300 trees, depth 4, `scale_pos_weight` = negatives / positives.
- **IsolationForest:** 200 trees. It is unsupervised and never sees labels. Its scores are scaled
  to 0-1 using the training median and 99.5th percentile.
- **Evaluation:** 30% of **customers** are held out (`GroupShuffleSplit`), so no customer appears
  in both training and test. The deployed model is then refitted on all rows.

Results on the default dataset (seed 42, 24,878 transactions, 141 labelled fraud; 7,959 holdout
rows with 51 fraud):

| Detector at the alert threshold | Precision | Recall | Caught / missed / false alarms |
|---|---|---|---|
| Rules only | 1.000 | 0.529 | 27 / 24 / 0 |
| XGBoost alone (P ≥ 0.5) | 0.978 | 0.882 | 45 / 6 / 1 |
| **Blended engine (deployed configuration)** | **0.978** | **0.882** | **45 / 6 / 1** |

XGBoost holdout ROC AUC is 0.9998 and PR AUC 0.982; the IsolationForest holdout ROC AUC is 0.991.

**How the default weights were chosen:** the first default (0.5 / 0.4 / 0.1) capped a score with
no rule hits at 50, so confident ML-only detections (the early part of a rapid-purchase burst)
were missed. Candidates were compared on the customer holdout with two seeds:

| Weights (rules / ML / anomaly) | Recall, seed 42 | Recall, seed 7 | Precision |
|---|---|---|---|
| 0.50 / 0.40 / 0.10 | 0.804 | 0.868 | 0.98-1.00 |
| 0.45 / 0.45 / 0.10 | 0.882 | 1.000 | 0.98-1.00 |

### Caveats (read before trusting these numbers)

- **The data is synthetic, and the same author wrote the fraud scenarios, the rules and the
  features.** That is circular, so these metrics measure internal consistency, not real-world
  performance. Real data will be noisier and the metrics much lower.
- Fraud is injected only in the last 21 days, and only into the scenario shapes the generator
  knows. New attack patterns will not be in the training data.
- The holdout is grouped by customer, not by time. A time-based backtest becomes meaningful once
  the data covers fraud across a longer period.
- Precision is measured on about 8,000 holdout transactions. At production volumes even a 0.01%
  false-positive rate means many alerts per day, so the threshold needs tuning on real data.

## Artefact safety

`data/models/<version>/` contains `xgb.json` (XGBoost's own JSON, no pickle),
`iforest.joblib` (pickle-based) and `meta.json`. On load the registry:

1. refuses paths outside `data/models/`;
2. checks each file's SHA-256 against the value stored in `ml_models.artifact_hashes` at
   training time, and only then unpickles anything;
3. refuses a model whose feature list differs from the code's.

If the active model fails any check, scoring falls back to rules only and logs an error. It
never scores with an unverified model.

## Alerts

There is at most one alert per transaction, enforced by a unique index. Re-scoring updates an
existing alert's scores but keeps the analyst's status. Allowed status changes:

| From | To |
|---|---|
| OPEN | UNDER_INVESTIGATION, DISMISSED, CONFIRMED_FRAUD |
| UNDER_INVESTIGATION | OPEN, DISMISSED, CONFIRMED_FRAUD |
| DISMISSED | OPEN |
| CONFIRMED_FRAUD | none here (final; reversal belongs to the approval workflow in Phase 8) |

Dismissing or confirming requires a comment of at least 5 characters. Every change is audited as
`ALERT_STATUS_CHANGED`, and the alert detail returns this history.

## Ingestion (simulated)

`POST /api/v1/transactions` (`transactions:ingest`, ADMIN) validates the request, stores the
transaction, scores it immediately and raises an alert if needed. It never moves money, changes
balances or contacts any system. Validation rejects:

- an account, card or payee that belongs to another customer;
- an inactive account, a blocked card or a blocked payee;
- a currency that differs from the account currency;
- a time more than 5 minutes in the future or more than 30 days in the past;
- the wrong fields for the transaction type (for example a transfer without a payee), or an invalid channel for the type;
- unknown fields such as `is_fraud_label` or `risk_score`.

## Operations

```powershell
.\.venv\Scripts\python -m app.cli train-model   # train, activate, re-score everything (~1 min)
.\.venv\Scripts\python -m app.cli score-all     # re-score with the active model and config
```

Performance on the default dataset: batch features take about 6 s and a full re-score 10-16 s;
single-transaction scoring takes about 8 ms. Training takes about 18 s.

## Known limitations

- An ingested back-dated transaction changes the history of later transactions, but those are
  not re-scored until the next `score-all`.
- Single scoring replays the customer's full history. That is fine at about 125 transactions per
  customer; production needs bounded windows or precomputed aggregates (a feature store).
- Training and re-scoring run synchronously in the request. They need a background job queue
  before real volumes.
- The model registry cache is per process.
- Old model directories are kept on disk (inactive) and are not pruned.

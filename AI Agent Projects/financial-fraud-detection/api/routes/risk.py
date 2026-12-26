"""Fraud detection endpoints: ingestion, risk assessments, alerts, behaviour, rules/config, models."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query, status

from api.deps import (
    AlertServiceDep,
    BehaviourServiceDep,
    IngestionServiceDep,
    RiskServiceDep,
    require,
)
from ml.config import RiskConfig
from ml.rules import DEFAULT_RULES
from models.enums import AlertStatus, RiskCategory
from schemas.common import Page
from schemas.risk import (
    AlertDetail,
    AlertStatusUpdate,
    AlertSummary,
    IngestResponse,
    ModelInfo,
    RiskAssessmentRead,
    RiskConfigRead,
    RiskConfigUpdate,
    RiskSummary,
    RuleInfo,
    TransactionCreate,
)
from security.permissions import P
from security.principal import Principal
from services.errors import NotFoundError

router = APIRouter(tags=["fraud detection"])

EntityId = Annotated[str, Path(min_length=1, max_length=36, pattern=r"^[A-Za-z0-9\-]+$")]
Ingest = Annotated[Principal, Depends(require(P.TRANSACTIONS_INGEST))]
Triage = Annotated[Principal, Depends(require(P.ALERTS_TRIAGE))]
RulesAdmin = Annotated[Principal, Depends(require(P.RULES_MANAGE))]
MlAdmin = Annotated[Principal, Depends(require(P.ML_MANAGE))]
ALERTS = [Depends(require(P.ALERTS_READ))]
TRANSACTIONS = [Depends(require(P.TRANSACTIONS_READ))]
DASHBOARD = [Depends(require(P.DASHBOARD_READ))]


def _assessment(txn_id: str, a: Any) -> RiskAssessmentRead:
    return RiskAssessmentRead(transaction_id=txn_id, score=a.score, category=a.category, rule_score=a.rule_score,
                              ml_score=a.ml_score, anomaly_score=a.anomaly_score, factors=a.factors,
                              triggered_rules=a.triggered_rules, model_version=a.model_version,
                              config_version=a.config_version, is_alert=a.is_alert, basis=a.basis)


# ------------------------------------------------------------------ ingestion
@router.post("/transactions", response_model=IngestResponse, status_code=status.HTTP_201_CREATED)
def ingest_transaction(body: TransactionCreate, actor: Ingest, service: IngestionServiceDep) -> IngestResponse:
    """Simulated ingestion: validate, store and score one transaction. No money moves."""
    from sqlalchemy import select

    from models.fraud import CustomerChallenge

    txn, assessment, alert = service.ingest(actor, body)
    challenge_id = service.session.scalar(select(CustomerChallenge.id)
                                          .where(CustomerChallenge.transaction_id == txn.id))
    return IngestResponse(transaction_id=txn.id, status=txn.status, assessment=_assessment(txn.id, assessment),
                          alert_id=alert.id if alert else None, challenge_id=challenge_id)


@router.get("/transactions/{transaction_id}/risk", response_model=RiskAssessmentRead, dependencies=ALERTS)
def transaction_risk(transaction_id: EntityId, service: RiskServiceDep) -> RiskAssessmentRead:
    """Explain a transaction with the active model and configuration (not saved).

    ``stored_score`` is the score saved at the last scoring run; it differs only if the model
    or configuration changed since then.
    """
    from models.banking import Transaction

    txn = service.session.get(Transaction, transaction_id)
    if txn is None:
        raise NotFoundError("Transaction", transaction_id)
    _, features = service.single_features(transaction_id)
    result = _assessment(transaction_id, service.engine().score_many([features])[0])
    result.stored_score = txn.risk_score
    result.scored_at = txn.scored_at
    return result


@router.get("/customers/{customer_id}/behaviour", dependencies=TRANSACTIONS)
def customer_behaviour(customer_id: EntityId, service: BehaviourServiceDep) -> dict[str, Any]:
    return service.profile(customer_id)


# --------------------------------------------------------------------- alerts
@router.get("/alerts", response_model=Page[AlertSummary], dependencies=ALERTS)
def list_alerts(
    service: AlertServiceDep,
    status_filter: Annotated[AlertStatus | None, Query(alias="status")] = None,
    category: RiskCategory | None = None,
    min_score: Annotated[float | None, Query(ge=0, le=100)] = None,
    customer_id: Annotated[str | None, Query(max_length=36, pattern=r"^[A-Za-z0-9\-]+$")] = None,
    transaction_id: Annotated[str | None, Query(max_length=36, pattern=r"^[A-Za-z0-9\-]+$")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[AlertSummary]:
    """``transaction_id`` matches any part of the ID, case-insensitive."""
    return service.list_alerts(status=status_filter, category=category, min_score=min_score,
                               customer_id=customer_id, transaction_id=transaction_id, limit=limit, offset=offset)


@router.get("/alerts/{alert_id}", response_model=AlertDetail, dependencies=ALERTS)
def get_alert(alert_id: EntityId, service: AlertServiceDep) -> AlertDetail:
    return service.get_alert(alert_id)


@router.patch("/alerts/{alert_id}", response_model=AlertDetail)
def update_alert(alert_id: EntityId, body: AlertStatusUpdate, actor: Triage, service: AlertServiceDep) -> AlertDetail:
    return service.change_status(actor, alert_id, body.status, body.comment)


# --------------------------------------------------------------- risk summary
@router.get("/data/risk-summary", response_model=RiskSummary, dependencies=DASHBOARD)
def risk_summary(service: RiskServiceDep) -> RiskSummary:
    return RiskSummary(**service.summary())


# ------------------------------------------------------------- rules / config
@router.get("/risk/rules", response_model=list[RuleInfo], dependencies=ALERTS)
def list_rules(service: RiskServiceDep) -> list[RuleInfo]:
    _, config = service.active_config()
    out = []
    for rule in DEFAULT_RULES:
        o = config.rules.get(rule.code)
        out.append(RuleInfo(code=rule.code, label=rule.label, description=rule.description,
                            default_points=rule.points, default_params=rule.params,
                            enabled=o.enabled if o else True,
                            points=o.points if o and o.points is not None else rule.points,
                            params={**rule.params, **(o.params if o else {})}))
    return out


@router.get("/risk/config", response_model=RiskConfigRead, dependencies=ALERTS)
def get_config(service: RiskServiceDep) -> RiskConfigRead:
    version, config = service.active_config()
    row = service.data.latest_settings()
    return RiskConfigRead(version=version, config=config, created_at=row.created_at if row else None,
                          comment=row.comment if row else "")


@router.put("/risk/config", response_model=RiskConfigRead)
def update_config(body: RiskConfigUpdate, actor: RulesAdmin, service: RiskServiceDep) -> RiskConfigRead:
    """Creates a new configuration version. Existing scores keep their old version until re-scored."""
    version, config = service.update_config(actor, body.config, body.comment)
    return RiskConfigRead(version=version, config=config, comment=body.comment)


@router.get("/risk/config/history", response_model=list[RiskConfigRead], dependencies=ALERTS)
def config_history(service: RiskServiceDep) -> list[RiskConfigRead]:
    return [RiskConfigRead(version=r.version, config=RiskConfig.model_validate(r.config), created_at=r.created_at,
                           comment=r.comment) for r in service.history()]


# --------------------------------------------------------------------- models
@router.get("/risk/models", response_model=list[ModelInfo], dependencies=ALERTS)
def list_models(service: RiskServiceDep) -> list[ModelInfo]:
    return [ModelInfo(version=m.version, algorithm=m.algorithm, trained_at=m.trained_at,
                      training_rows=m.training_rows, metrics=m.metrics, is_active=m.is_active)
            for m in service.models()]


@router.post("/risk/models/train", response_model=ModelInfo, status_code=status.HTTP_201_CREATED)
def train(actor: MlAdmin, service: RiskServiceDep) -> ModelInfo:
    """Train on labelled synthetic history and activate the new model. Runs synchronously (~20 s)."""
    m = service.train(actor)
    return ModelInfo(version=m.version, algorithm=m.algorithm, trained_at=m.trained_at,
                     training_rows=m.training_rows, metrics=m.metrics, is_active=m.is_active)


@router.post("/risk/rescore")
def rescore(actor: MlAdmin, service: RiskServiceDep) -> dict[str, Any]:
    """Re-score every transaction with the active model and configuration."""
    return service.rescore_all(actor)

"""Risk engine use cases: configuration, model registry, scoring (single and batch), training."""

from __future__ import annotations

import hashlib
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import numpy as np
from sqlalchemy import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.logging_config import get_logger
from ml.config import RiskConfig
from ml.features import FeatureEngine, TxnEvent, to_vector
from ml.model import FraudModel, ModelIntegrityError, detection_metrics, train_model
from ml.scoring import RiskAssessment, RiskEngine
from models.enums import AlertStatus, RiskCategory, TransactionStatus
from models.fraud import FraudAlert
from models.system import MLModelRecord, RiskEngineSettings
from repositories.risk import RiskDataRepository
from security.audit import AuditAction, AuditService
from security.principal import Principal
from services.errors import BusinessRuleError, ConflictError, NotFoundError

logger = get_logger(__name__)


def _utcnow() -> datetime:
    return datetime.now(UTC)


class ModelRegistry:
    """Process-wide cache of loaded models, keyed by version. Loading verifies artefact hashes."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._cache: dict[str, FraudModel] = {}
        self._lock = threading.Lock()

    def load(self, record: MLModelRecord) -> FraudModel:
        with self._lock:
            model = self._cache.get(record.version)
            if model is None:
                model = FraudModel.load(
                    self.settings.models_dir / record.version, record.artifact_hashes, root=self.settings.models_dir
                )
                model.metrics = record.metrics
                self._cache = {record.version: model}  # keep only the active model in memory
            return model

    def put(self, model: FraudModel) -> None:
        with self._lock:
            self._cache = {model.version: model}


class RiskService:
    def __init__(self, session: Session, settings: Settings, registry: ModelRegistry,
                 clock: Callable[[], datetime] = _utcnow) -> None:
        self.session = session
        self.settings = settings
        self.registry = registry
        self.clock = clock
        self.data = RiskDataRepository(session)
        self.audit = AuditService(session)

    # -------------------------------------------------------------- config
    def active_config(self) -> tuple[int, RiskConfig]:
        row = self.data.latest_settings()
        if row is None:
            # Two processes can both see "no config" and both create version 1. The unique
            # version column makes one of them fail; that one re-reads the winner's row.
            config = RiskConfig()
            try:
                with self.session.begin_nested():
                    self.session.add(RiskEngineSettings(version=1, config=config.model_dump(),
                                                        comment="Default configuration"))
            except IntegrityError:
                row = self.data.latest_settings()
                if row is None:
                    raise
                return row.version, RiskConfig.model_validate(row.config)
            return 1, config
        return row.version, RiskConfig.model_validate(row.config)

    def update_config(self, actor: Principal, config: RiskConfig, comment: str) -> tuple[int, RiskConfig]:
        old_version, old = self.active_config()
        version = self.data.next_settings_version()
        try:
            with self.session.begin_nested():
                self.session.add(RiskEngineSettings(version=version, config=config.model_dump(),
                                                    created_by_id=actor.user_id, comment=comment[:500]))
        except IntegrityError as exc:
            raise ConflictError("The risk configuration was changed by someone else; reload and retry") from exc
        self.audit.record(AuditAction.RISK_CONFIG_UPDATED, actor_id=actor.user_id, entity_type="RISK_CONFIG",
                          entity_id=str(version), details={"previous_version": old_version, "comment": comment[:200],
                                                           "new": config.model_dump(mode="json")})
        self.session.flush()
        return version, config

    def history(self, limit: int = 20) -> list[RiskEngineSettings]:
        from sqlalchemy import select

        return list(self.session.scalars(
            select(RiskEngineSettings).order_by(RiskEngineSettings.version.desc()).limit(limit)))

    # --------------------------------------------------------------- model
    def active_model(self) -> FraudModel | None:
        record = self.data.active_model_record()
        if record is None:
            return None
        try:
            return self.registry.load(record)
        except ModelIntegrityError:
            # Never score with a tampered or missing model; fall back to rules and make it visible.
            logger.exception("Active model failed integrity check; scoring with rules only",
                             extra={"model_version": record.version})
            return None

    def engine(self) -> RiskEngine:
        version, config = self.active_config()
        return RiskEngine(config, version, self.active_model())

    # ------------------------------------------------------------ features
    def batch_features(self) -> list[tuple[TxnEvent, dict[str, float]]]:
        engine = FeatureEngine(self.data.home_countries(), self.data.beneficiaries(), self.data.merchants())
        return list(engine.replay(self.data.all_transactions(), self.data.all_logins()))

    def single_features(self, transaction_id: str) -> tuple[TxnEvent, dict[str, float]]:
        txn = self.data.transaction_event(transaction_id)
        if txn is None:
            raise NotFoundError("Transaction", transaction_id)
        history, logins = self.data.history_for(txn)
        customers = {txn.customer_id} | {t.customer_id for t in history}
        engine = FeatureEngine(self.data.home_countries(customers), self.data.beneficiaries(customers),
                               self.data.merchants())
        result = list(engine.replay([*history, txn], logins, emit={txn.id}))
        return result[0]

    # ------------------------------------------------------------- scoring
    def score_transaction(self, transaction_id: str) -> RiskAssessment:
        txn, features = self.single_features(transaction_id)
        assessment = self.engine().score_many([features])[0]
        self._persist([(txn.id, assessment)])
        return assessment

    def rescore_all(self, actor: Principal | None = None) -> dict[str, Any]:
        rows = self.batch_features()
        engine = self.engine()
        assessments = engine.score_many([f for _, f in rows])
        pairs = [(txn.id, a) for (txn, _), a in zip(rows, assessments, strict=True)]
        summary = self._persist(pairs)
        summary.update({"model_version": engine.model.version if engine.model else None,
                        "config_version": engine.config_version})
        self.audit.record(AuditAction.TRANSACTIONS_RESCORED, actor_type="USER" if actor else "SYSTEM",
                          actor_id=actor.user_id if actor else None, details=summary)
        return summary

    def _persist(self, pairs: list[tuple[str, RiskAssessment]]) -> dict[str, Any]:
        now = self.clock()
        ids = [tid for tid, _ in pairs]
        statuses = self.data.statuses(ids)
        alerts = self.data.alerts_for(ids)
        txn_rows: list[dict[str, Any]] = []
        new_alerts: list[dict[str, Any]] = []
        counts = {c.value: 0 for c in RiskCategory}
        for tid, a in pairs:
            counts[a.category] += 1
            status = statuses[tid]
            if a.is_alert and status == TransactionStatus.COMPLETED:
                status = TransactionStatus.FLAGGED
            elif not a.is_alert and status == TransactionStatus.FLAGGED and tid not in alerts:
                status = TransactionStatus.COMPLETED
            txn_rows.append({"b_id": tid, "b_score": a.score, "b_category": a.category, "b_factors": a.factors,
                             "b_scored_at": now, "b_status": status})
            fields = {"risk_score": a.score, "risk_category": RiskCategory(a.category), "risk_factors": a.factors,
                      "triggered_rules": a.triggered_rules, "rule_score": a.rule_score, "ml_score": a.ml_score,
                      "anomaly_score": a.anomaly_score, "model_version": a.model_version,
                      "config_version": a.config_version}
            existing = alerts.get(tid)
            if existing is not None:
                # Keep the analyst's status decision; refresh the scores and explanation.
                for key, value in fields.items():
                    setattr(existing, key, value)
                existing.updated_at = now
            elif a.is_alert:
                new_alerts.append({"id": str(uuid.uuid4()), "transaction_id": tid, "status": AlertStatus.OPEN, "created_at": now,
                                   "updated_at": now, **fields})
        self.data.update_transaction_risk(txn_rows)
        if new_alerts:
            connection = self.session.connection()
            for start in range(0, len(new_alerts), 1000):
                connection.execute(insert(FraudAlert.__table__), new_alerts[start:start + 1000])
        self.session.flush()
        return {"scored": len(pairs), "new_alerts": len(new_alerts),
                "alerts": sum(1 for _, a in pairs if a.is_alert), "by_category": counts}

    def summary(self) -> dict[str, Any]:
        from sqlalchemy import func, select

        from models.banking import Transaction

        by_category = {c.value: 0 for c in RiskCategory}
        for category, n in self.session.execute(
                select(Transaction.risk_category, func.count()).where(Transaction.risk_category.is_not(None))
                .group_by(Transaction.risk_category)):
            by_category[category.value] = int(n)
        by_status = {s.value: 0 for s in AlertStatus}
        for status, n in self.session.execute(select(FraudAlert.status, func.count()).group_by(FraudAlert.status)):
            by_status[status.value] = int(n)
        record = self.data.active_model_record()
        version, _ = self.active_config()
        return {"scored_transactions": sum(by_category.values()), "by_category": by_category,
                "alerts_by_status": by_status, "alerts_total": sum(by_status.values()),
                "model_version": record.version if record else None, "config_version": version}

    def models(self) -> list[MLModelRecord]:
        from sqlalchemy import select

        return list(self.session.scalars(select(MLModelRecord).order_by(MLModelRecord.trained_at.desc()).limit(20)))

    # ------------------------------------------------------------ training
    def train(self, actor: Principal | None = None, *, seed: int = 42, activate: bool = True) -> MLModelRecord:
        rows = self.batch_features()
        labels = self.data.training_labels()
        if not rows:
            raise BusinessRuleError("No transactions to train on; load data first")
        X = np.array([to_vector(f) for _, f in rows], dtype=np.float32)
        y = np.array([int(labels[txn.id]) for txn, _ in rows])
        groups = np.array([txn.customer_id for txn, _ in rows])
        if y.sum() < 10:
            raise BusinessRuleError("Too few labelled fraud transactions to train a model (need at least 10)")

        now = self.clock()
        digest = hashlib.sha256(X.tobytes() + y.tobytes()).hexdigest()[:8]
        version = f"fraud-{now:%Y%m%d%H%M%S}-{digest}"
        try:
            result = train_model(X, y, groups, version=version, seed=seed)
        except ValueError as exc:
            raise BusinessRuleError(str(exc)) from exc
        model = result.model
        model.metrics["engine_holdout"] = self._engine_holdout(rows, y, result.holdout_model, result.test_index)

        hashes = model.save(self.settings.models_dir / version)
        if activate:
            self.data.deactivate_models()
        record = MLModelRecord(version=version, algorithm="xgboost.XGBClassifier + sklearn.IsolationForest",
                               trained_at=now, training_rows=int(len(y)), feature_names=list(model.feature_names),
                               metrics=model.metrics, artifact_dir=version, artifact_hashes=hashes,
                               is_active=activate, trained_by_id=actor.user_id if actor else None)
        self.session.add(record)
        self.session.flush()
        if activate:
            self.registry.put(model)
        self.audit.record(AuditAction.MODEL_TRAINED, actor_type="USER" if actor else "SYSTEM",
                          actor_id=actor.user_id if actor else None, entity_type="ML_MODEL", entity_id=version,
                          details={"rows": int(len(y)), "positives": int(y.sum()), "activated": activate,
                                   "holdout_pr_auc": model.metrics["holdout"]["pr_auc"]})
        return record

    def _engine_holdout(self, rows: list[tuple[TxnEvent, dict[str, float]]], y: np.ndarray,
                        holdout_model: FraudModel, test_index: np.ndarray) -> dict[str, Any]:
        """Alerting quality on customers the model never saw: rules only versus the full blend."""
        version, config = self.active_config()
        features = [rows[i][1] for i in test_index]
        y_test = y[test_index]
        rules_only = RiskEngine(config, version, None).score_many(features)
        blended = RiskEngine(config, version, holdout_model).score_many(features)
        return {
            "alert_threshold": config.alert_threshold,
            "config_version": version,
            "rules_only": detection_metrics(y_test, np.array([a.is_alert for a in rules_only])),
            "blended": detection_metrics(y_test, np.array([a.is_alert for a in blended])),
        }

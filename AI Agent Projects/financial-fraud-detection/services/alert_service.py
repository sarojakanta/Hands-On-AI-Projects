"""Fraud alert queries and triage."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from models.banking import Transaction
from models.enums import AlertStatus, RiskCategory
from models.fraud import FraudAlert
from models.system import AuditLog
from schemas.common import Page
from schemas.risk import AlertDetail, AlertSummary
from security.audit import AuditAction, AuditService
from security.principal import Principal
from services.errors import BusinessRuleError, NotFoundError

# CONFIRMED_FRAUD is final here: changing it needs the approval workflow (Phase 8).
ALLOWED_TRANSITIONS: dict[AlertStatus, set[AlertStatus]] = {
    AlertStatus.OPEN: {AlertStatus.UNDER_INVESTIGATION, AlertStatus.DISMISSED, AlertStatus.CONFIRMED_FRAUD},
    AlertStatus.UNDER_INVESTIGATION: {AlertStatus.OPEN, AlertStatus.DISMISSED, AlertStatus.CONFIRMED_FRAUD},
    AlertStatus.DISMISSED: {AlertStatus.OPEN},
    AlertStatus.CONFIRMED_FRAUD: set(),
}
COMMENT_REQUIRED = {AlertStatus.DISMISSED, AlertStatus.CONFIRMED_FRAUD}
ALERT_STATUS_CHANGED = AuditAction.ALERT_STATUS_CHANGED


def _summary(alert: FraudAlert, txn: Transaction | None) -> dict:  # type: ignore[type-arg]
    data = AlertSummary.model_validate(alert).model_dump()
    if txn is not None:
        data.update(customer_id=txn.customer_id, amount=txn.amount, transaction_type=txn.transaction_type.value,
                    occurred_at=txn.occurred_at)
    return data


class AlertService:
    def __init__(self, session: Session) -> None:
        self.session = session
        self.audit = AuditService(session)

    def list_alerts(self, *, status: AlertStatus | None, category: RiskCategory | None, min_score: float | None,
                    customer_id: str | None, limit: int, offset: int,
                    transaction_id: str | None = None) -> Page[AlertSummary]:
        stmt = select(FraudAlert, Transaction).join(Transaction, Transaction.id == FraudAlert.transaction_id)
        if status:
            stmt = stmt.where(FraudAlert.status == status)
        if category:
            stmt = stmt.where(FraudAlert.risk_category == category)
        if min_score is not None:
            stmt = stmt.where(FraudAlert.risk_score >= min_score)
        if customer_id:
            stmt = stmt.where(Transaction.customer_id == customer_id)
        if transaction_id:
            stmt = stmt.where(Transaction.id.ilike(f"%{transaction_id}%"))
        total = int(self.session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
        rows = self.session.execute(
            stmt.order_by(FraudAlert.risk_score.desc(), Transaction.occurred_at.desc()).limit(limit).offset(offset)
        ).all()
        return Page(items=[AlertSummary(**_summary(a, t)) for a, t in rows], total=total, limit=limit, offset=offset)

    def _get(self, alert_id: str) -> FraudAlert:
        alert = self.session.get(FraudAlert, alert_id)
        if alert is None:
            raise NotFoundError("Alert", alert_id)
        return alert

    def get_alert(self, alert_id: str) -> AlertDetail:
        alert = self._get(alert_id)
        txn = self.session.get(Transaction, alert.transaction_id)
        history = self.session.scalars(
            select(AuditLog).where(AuditLog.entity_type == "ALERT", AuditLog.entity_id == alert.id)
            .order_by(AuditLog.occurred_at)
        ).all()
        txn_view = {}
        if txn is not None:
            txn_view = {"id": txn.id, "customer_id": txn.customer_id, "account_id": txn.account_id,
                        "card_id": txn.card_id, "merchant_id": txn.merchant_id, "beneficiary_id": txn.beneficiary_id,
                        "transaction_type": txn.transaction_type.value, "channel": txn.channel.value,
                        "amount": str(txn.amount), "currency": txn.currency, "occurred_at": txn.occurred_at.isoformat(),
                        "country": txn.country, "city": txn.city, "status": txn.status.value}
        return AlertDetail(
            **_summary(alert, txn), risk_factors=alert.risk_factors, anomaly_score=alert.anomaly_score,
            model_version=alert.model_version, config_version=alert.config_version, transaction=txn_view,
            history=[{"at": h.occurred_at.isoformat(), "actor_id": h.actor_id, "from": h.details.get("from"),
                      "to": h.details.get("to"), "comment": h.details.get("comment", "")} for h in history],
        )

    def change_status(self, actor: Principal, alert_id: str, new_status: AlertStatus, comment: str) -> AlertDetail:
        alert = self._get(alert_id)
        old = alert.status
        if new_status == old:
            raise BusinessRuleError(f"Alert is already {old.value}")
        if new_status not in ALLOWED_TRANSITIONS[old]:
            raise BusinessRuleError(f"Cannot change alert from {old.value} to {new_status.value}")
        if new_status in COMMENT_REQUIRED and len(comment.strip()) < 5:
            raise BusinessRuleError(f"A comment of at least 5 characters is required for {new_status.value}")
        alert.status = new_status
        self.audit.record(ALERT_STATUS_CHANGED, actor_id=actor.user_id, entity_type="ALERT", entity_id=alert.id,
                          details={"from": old.value, "to": new_status.value, "comment": comment.strip(),
                                   "transaction_id": alert.transaction_id})
        self.session.flush()
        return self.get_alert(alert_id)

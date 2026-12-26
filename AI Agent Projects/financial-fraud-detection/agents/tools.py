"""Agent tools. Every call goes through the Policy Enforcement Engine as the acting user.

Agents only hold READ tools plus ``action.propose`` (PREPARE), which creates a PENDING approval
request. No agent tool can execute an action; EXECUTE tools are refused for agents by the engine.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, TypeVar

from sqlalchemy import select

from knowledge_graph.service import get_graph_service
from ml.behaviour import build_profile
from models.banking import Beneficiary, Customer, Transaction
from models.enums import ApprovalActionType, ApprovalStatus, DocumentCategory
from models.fraud import ApprovalRequest, FraudAlert
from orchestration.context import RunContext
from repositories.risk import RiskDataRepository
from security.audit import AuditAction, AuditService
from security.policy_engine import PolicyRequest
from services.knowledge_service import KnowledgeService
from services.risk_service import RiskService

T = TypeVar("T")


def txn_view(t: Transaction) -> dict[str, Any]:
    """Trusted, system-generated fields only. ``description`` is caller-supplied and handled separately."""
    return {"id": t.id, "customer_id": t.customer_id, "account_id": t.account_id, "card_id": t.card_id,
            "merchant_id": t.merchant_id, "beneficiary_id": t.beneficiary_id,
            "transaction_type": t.transaction_type.value, "channel": t.channel.value, "amount": float(t.amount),
            "currency": t.currency, "occurred_at": t.occurred_at.isoformat(), "country": t.country, "city": t.city,
            "device_id": t.device_id, "ip_address": t.ip_address, "status": t.status.value,
            "risk_score": t.risk_score, "risk_category": t.risk_category.value if t.risk_category else None}


class AgentTools:
    def __init__(self, ctx: RunContext) -> None:
        self.ctx = ctx

    def _invoke(self, tool: str, agent: str, resource_type: str | None, resource_id: str | None,
                func: Callable[[], T]) -> T:
        return self.ctx.policy.invoke(PolicyRequest(tool=tool, principal=self.ctx.principal, agent_name=agent,
                                                    resource_type=resource_type, resource_id=resource_id),
                                      self.ctx.session, func)

    def _risk(self) -> RiskService:
        return RiskService(self.ctx.session, self.ctx.settings, self.ctx.model_registry)

    # ------------------------------------------------------------- READ
    def load_case(self, agent: str, transaction_id: str) -> dict[str, Any]:
        def load() -> dict[str, Any]:
            s = self.ctx.session
            txn = s.get(Transaction, transaction_id)
            if txn is None:
                raise LookupError(f"Transaction {transaction_id} not found")
            customer = s.get(Customer, txn.customer_id)
            alert = s.scalar(select(FraudAlert).where(FraudAlert.transaction_id == txn.id))
            ben = s.get(Beneficiary, txn.beneficiary_id) if txn.beneficiary_id else None
            return {"transaction": txn_view(txn), "description": txn.description or "",
                    "customer": {"id": customer.id, "home_country": customer.home_country,
                                 "home_city": customer.home_city, "segment": customer.segment.value,
                                 "kyc_status": customer.kyc_status.value,
                                 "customer_since": customer.customer_since.isoformat()} if customer else None,
                    "customer_name": customer.full_name if customer else "",
                    "beneficiary": {"id": ben.id, "country": ben.country, "bank_name": ben.bank_name,
                                    "added_on": ben.added_on.isoformat(), "internal": ben.internal_account_id
                                    is not None} if ben else None,
                    "alert": {"id": alert.id, "risk_score": alert.risk_score, "status": alert.status.value,
                              "triggered_rules": alert.triggered_rules} if alert else None}
        return self._invoke("transactions.read", agent, "TRANSACTION", transaction_id, load)

    def risk_assessment(self, agent: str, transaction_id: str) -> dict[str, Any]:
        def assess() -> dict[str, Any]:
            service = self._risk()
            _, features = service.single_features(transaction_id)
            a = service.engine().score_many([features])[0]
            return {"score": a.score, "category": a.category, "rule_score": a.rule_score, "ml_score": a.ml_score,
                    "anomaly_score": a.anomaly_score, "factors": a.factors, "triggered_rules": a.triggered_rules,
                    "model_version": a.model_version, "config_version": a.config_version, "basis": a.basis,
                    "is_alert": a.is_alert, "features": features}
        return self._invoke("transactions.read", agent, "TRANSACTION", transaction_id, assess)

    def recent_transactions(self, agent: str, customer_id: str, until: datetime, hours: int = 48) -> list[dict[str, Any]]:
        def recent() -> list[dict[str, Any]]:
            rows = self.ctx.session.scalars(
                select(Transaction).where(Transaction.customer_id == customer_id,
                                          Transaction.occurred_at >= until - timedelta(hours=hours),
                                          Transaction.occurred_at <= until + timedelta(hours=hours))
                .order_by(Transaction.occurred_at).limit(100))
            return [txn_view(t) for t in rows]
        return self._invoke("transactions.read", agent, "CUSTOMER", customer_id, recent)

    def customer_profile(self, agent: str, customer_id: str, as_of: datetime) -> dict[str, Any]:
        def profile() -> dict[str, Any]:
            txns, logins = RiskDataRepository(self.ctx.session).customer_events(customer_id)
            added = list(self.ctx.session.scalars(select(Beneficiary.added_on)
                                                  .where(Beneficiary.customer_id == customer_id)))
            recent_logins = sorted((e for e in logins if as_of - timedelta(hours=24) <= e.occurred_at <= as_of),
                                   key=lambda e: e.occurred_at)
            return {**build_profile(txns, logins, as_of=as_of, beneficiaries_added=added),
                    "logins_24h": [{"at": e.occurred_at.isoformat(), "outcome": e.outcome, "device_id": e.device_id}
                                   for e in recent_logins][-20:]}
        return self._invoke("customer_profile.read", agent, "CUSTOMER", customer_id, profile)

    def related_entities(self, agent: str, transaction_id: str) -> dict[str, Any]:
        return self._invoke("graph.query", agent, "TRANSACTION", transaction_id,
                            lambda: get_graph_service(self.ctx.settings).related(self.ctx.session, transaction_id))

    def knowledge_search(self, agent: str, query: str, categories: list[DocumentCategory],
                         top_k: int = 4) -> list[dict[str, Any]]:
        service = KnowledgeService(self.ctx.session, self.ctx.settings, self.ctx.knowledge_index)
        return self._invoke("knowledge.search", agent, "KNOWLEDGE", None,
                            lambda: service.search(self.ctx.principal, query, categories=categories, top_k=top_k))

    # ---------------------------------------------------------- PREPARE
    def propose_action(self, agent: str, action: ApprovalActionType, target_type: str, target_id: str,
                       justification: str, details: dict[str, Any]) -> tuple[ApprovalRequest, bool]:
        """Create a PENDING approval request. Returns (request, created). Idempotent per case/action/target."""
        key = hashlib.sha256(f"{self.ctx.investigation_id}:{action.value}:{target_id}".encode()).hexdigest()

        def propose() -> tuple[ApprovalRequest, bool]:
            s = self.ctx.session
            existing = s.scalar(select(ApprovalRequest).where(ApprovalRequest.idempotency_key == key))
            if existing is not None:
                return existing, False
            request = ApprovalRequest(investigation_id=self.ctx.investigation_id, action_type=action,
                                      target_entity_type=target_type, target_entity_id=target_id,
                                      action_details=details, justification=justification[:2000],
                                      status=ApprovalStatus.PENDING, requested_by=f"agent:{agent}",
                                      requested_by_user_id=self.ctx.principal.user_id, idempotency_key=key)
            s.add(request)
            s.flush()
            AuditService(s).record(AuditAction.APPROVAL_REQUESTED, actor_type="AGENT", actor_id=agent,
                                   entity_type="APPROVAL", entity_id=request.id,
                                   details={"investigation_id": self.ctx.investigation_id, "action": action.value,
                                            "target_type": target_type, "target_id": target_id,
                                            "on_behalf_of": self.ctx.principal.user_id})
            return request, True
        return self._invoke("action.propose", agent, target_type, target_id, propose)

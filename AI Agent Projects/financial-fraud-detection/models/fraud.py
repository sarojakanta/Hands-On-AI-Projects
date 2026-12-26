"""Fraud alerts, investigations, agent executions, evidence and approvals."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, CheckConstraint, Float, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from models.enums import (
    AgentExecutionStatus,
    AlertStatus,
    ApprovalActionType,
    ApprovalStatus,
    ChallengeStatus,
    EvidenceType,
    InvestigationStatus,
    RiskCategory,
)
from models.types import UTCDateTime, str_enum


class FraudAlert(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "fraud_alerts"
    __table_args__ = (CheckConstraint("risk_score >= 0 AND risk_score <= 100", name="risk_score_range"),)

    # One alert per transaction: re-scoring updates the existing alert instead of duplicating it.
    transaction_id: Mapped[str] = mapped_column(
        ForeignKey("transactions.id", ondelete="CASCADE"), unique=True, index=True
    )
    risk_score: Mapped[float] = mapped_column(Float)
    risk_category: Mapped[RiskCategory] = mapped_column(str_enum(RiskCategory), index=True)
    status: Mapped[AlertStatus] = mapped_column(str_enum(AlertStatus), default=AlertStatus.OPEN, index=True)
    # Explainability: [{"source", "code", "label", "points", "detail"}], produced deterministically.
    risk_factors: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    triggered_rules: Mapped[list[str]] = mapped_column(JSON, default=list)
    rule_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    ml_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    anomaly_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    model_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    config_version: Mapped[int | None] = mapped_column(Integer, nullable=True)

    investigation: Mapped[Investigation | None] = relationship(back_populates="alert", uselist=False)


class Investigation(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "investigations"

    case_number: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    alert_id: Mapped[str] = mapped_column(
        ForeignKey("fraud_alerts.id", ondelete="CASCADE"), unique=True, index=True
    )
    status: Mapped[InvestigationStatus] = mapped_column(
        str_enum(InvestigationStatus), default=InvestigationStatus.OPEN, index=True
    )
    assigned_to_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    summary: Mapped[str] = mapped_column(Text, default="")
    report: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # LangGraph shared state snapshot (Phase 6).
    state: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    analyst_notes: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    # Agent run tracking. run_status: PENDING | RUNNING | COMPLETED | PARTIAL | FAILED
    run_status: Mapped[str] = mapped_column(String(16), default="PENDING", server_default="PENDING", index=True)
    run_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    run_started_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    run_finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    run_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_by_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # Set when a CLOSE_INVESTIGATION request is executed: CONFIRMED_FRAUD | FALSE_POSITIVE (Phase 8).
    outcome: Mapped[str | None] = mapped_column(String(32), nullable=True)

    alert: Mapped[FraudAlert] = relationship(back_populates="investigation")
    evidence: Mapped[list[InvestigationEvidence]] = relationship(
        back_populates="investigation", cascade="all, delete-orphan"
    )
    agent_executions: Mapped[list[AgentExecution]] = relationship(
        back_populates="investigation", cascade="all, delete-orphan"
    )
    approval_requests: Mapped[list[ApprovalRequest]] = relationship(back_populates="investigation")


class AgentExecution(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "agent_executions"
    __table_args__ = (Index("ix_agent_exec_inv_agent", "investigation_id", "agent_name"),)

    investigation_id: Mapped[str] = mapped_column(ForeignKey("investigations.id", ondelete="CASCADE"))
    agent_name: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[AgentExecutionStatus] = mapped_column(
        str_enum(AgentExecutionStatus), default=AgentExecutionStatus.PENDING
    )
    run_number: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    is_mock: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    llm_provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    llm_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    findings: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    investigation: Mapped[Investigation] = relationship(back_populates="agent_executions")


class InvestigationEvidence(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "investigation_evidence"

    investigation_id: Mapped[str] = mapped_column(
        ForeignKey("investigations.id", ondelete="CASCADE"), index=True
    )
    evidence_type: Mapped[EvidenceType] = mapped_column(str_enum(EvidenceType))
    source: Mapped[str] = mapped_column(String(128))  # agent name, rule id, document id...
    title: Mapped[str] = mapped_column(String(255))
    content: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # Citation for RAG evidence: document_id / version / chunk.
    document_version_id: Mapped[str | None] = mapped_column(
        ForeignKey("document_versions.id", ondelete="SET NULL"), nullable=True
    )

    investigation: Mapped[Investigation] = relationship(back_populates="evidence")


class ApprovalRequest(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Human-in-the-loop queue. Actions are simulated; nothing touches a real banking system."""

    __tablename__ = "approval_requests"

    investigation_id: Mapped[str | None] = mapped_column(
        ForeignKey("investigations.id", ondelete="SET NULL"), nullable=True, index=True
    )
    action_type: Mapped[ApprovalActionType] = mapped_column(str_enum(ApprovalActionType), index=True)
    target_entity_type: Mapped[str] = mapped_column(String(32))
    target_entity_id: Mapped[str] = mapped_column(String(64), index=True)
    action_details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    justification: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[ApprovalStatus] = mapped_column(
        str_enum(ApprovalStatus), default=ApprovalStatus.PENDING, index=True
    )
    requested_by: Mapped[str] = mapped_column(String(64))  # "agent:<name>" or "user:<username>"
    # The human the request was made for (the run starter for agent proposals). Four-eyes check.
    requested_by_user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    decided_by_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    decision_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    executed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    # Simulated effect ({"before": ..., "after": ...}) or the last execution error (kept APPROVED for retry).
    execution_result: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    execution_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Prevents duplicate execution of the same approved action.
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True)

    investigation: Mapped[Investigation | None] = relationship(back_populates="approval_requests")


class CustomerChallenge(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Simulated "Was this you?" message for a held transaction (in-app simulator; nothing is sent)."""

    __tablename__ = "customer_challenges"

    transaction_id: Mapped[str] = mapped_column(
        ForeignKey("transactions.id", ondelete="CASCADE"), unique=True, index=True
    )
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id", ondelete="CASCADE"), index=True)
    alert_id: Mapped[str | None] = mapped_column(ForeignKey("fraud_alerts.id", ondelete="SET NULL"), nullable=True)
    channel: Mapped[str] = mapped_column(String(16), default="IN_APP")
    message: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[ChallengeStatus] = mapped_column(
        str_enum(ChallengeStatus), default=ChallengeStatus.PENDING, index=True
    )
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime())
    answered_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    # Analyst decision on an expired/unanswered hold.
    resolved_by_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    resolution_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    # What happened: {"investigation_id", "approvals": [...], "transaction_status": ...}
    result: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

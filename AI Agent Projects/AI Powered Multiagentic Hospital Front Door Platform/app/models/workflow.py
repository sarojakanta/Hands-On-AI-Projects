"""Support tickets and human approval requests (human-in-the-loop)."""
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.clock import now
from app.database.base import Base


class SupportTicket(Base):
    __tablename__ = "support_tickets"
    __table_args__ = (
        CheckConstraint("status IN ('open','assigned','resolved','closed')", name="ticket_status"),
        CheckConstraint("priority IN ('low','normal','high','critical')", name="ticket_priority"),
        Index("ix_ticket_status_priority", "status", "priority"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    reference: Mapped[str] = mapped_column(String(20), unique=True)
    session_id: Mapped[str | None] = mapped_column(String(40), index=True, nullable=True)
    conversation_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    patient_id: Mapped[int | None] = mapped_column(ForeignKey("patients.id"), nullable=True)
    category: Mapped[str] = mapped_column(String(30), default="handoff")
    priority: Mapped[str] = mapped_column(String(10), default="normal")
    status: Mapped[str] = mapped_column(String(10), default="open")
    subject: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")  # PII-masked
    assigned_staff_id: Mapped[int | None] = mapped_column(ForeignKey("hospital_staff.id"), nullable=True)
    resolution_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class HumanApproval(Base):
    """A paused workflow waiting for an authorized staff decision."""

    __tablename__ = "human_approvals"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending','approved','rejected','modified','escalated')", name="approval_status"
        ),
        Index("ix_approval_status_type", "status", "type"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    reference: Mapped[str] = mapped_column(String(20), unique=True)
    type: Mapped[str] = mapped_column(String(30))
    status: Mapped[str] = mapped_column(String(10), default="pending")
    priority: Mapped[str] = mapped_column(String(10), default="normal")
    summary: Mapped[str] = mapped_column(String(300))
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    session_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    conversation_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    patient_id: Mapped[int | None] = mapped_column(ForeignKey("patients.id"), nullable=True)
    requested_by_agent: Mapped[str] = mapped_column(String(30), default="")
    required_role: Mapped[str] = mapped_column(String(20), default="approver")
    decided_by_staff_id: Mapped[int | None] = mapped_column(ForeignKey("hospital_staff.id"), nullable=True)
    decision_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    modified_payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    resumed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    resume_result_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)

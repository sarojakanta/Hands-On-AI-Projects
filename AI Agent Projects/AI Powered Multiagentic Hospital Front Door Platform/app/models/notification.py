"""Notifications and audit log."""
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.clock import now
from app.database.base import Base


class Notification(Base):
    """One message on one channel.

    status: queued (waiting to be sent) | sending (claimed by the worker) | retrying (temporary failure,
    ``next_attempt_at`` set) | sent (accepted by the provider; not proof of delivery) | failed (permanent
    error or retries used up) | blocked (recipient not allowed) | cancelled (no longer relevant, e.g. the
    appointment was cancelled before its reminder went out).
    """

    __tablename__ = "notifications"
    __table_args__ = (Index("ix_notif_patient", "patient_id", "kind"), Index("ix_notif_appt", "appointment_id", "kind"),
                      Index("ix_notif_due", "status", "next_attempt_at"),
                      Index("uq_notif_dedupe_key", "dedupe_key", unique=True))

    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int | None] = mapped_column(ForeignKey("patients.id"), nullable=True)
    appointment_id: Mapped[int | None] = mapped_column(ForeignKey("appointments.id"), nullable=True)
    session_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    channel: Mapped[str] = mapped_column(String(10))  # sms | email
    # otp | confirmation | cancellation | reschedule | reminder | reminder_24h | reminder_2h | general | test
    kind: Mapped[str] = mapped_column(String(30))
    recipient_masked: Mapped[str] = mapped_column(String(80))
    subject: Mapped[str] = mapped_column(String(160), default="")
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(12), default="queued")
    provider_name: Mapped[str | None] = mapped_column(String(20), nullable=True)
    provider_message_id: Mapped[str | None] = mapped_column(String(160), nullable=True)
    attempt_count: Mapped[int] = mapped_column(default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    failed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # Prevents duplicates, e.g. "reminder_24h:<appointment id>:sms". NULL for messages that may repeat.
    dedupe_key: Mapped[str | None] = mapped_column(String(120), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=now, onupdate=now)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (Index("ix_audit_action", "action", "outcome"), Index("ix_audit_ts", "timestamp"))

    id: Mapped[int] = mapped_column(primary_key=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime, default=now)
    actor_type: Mapped[str] = mapped_column(String(20))  # patient_session | staff | agent | system
    actor_id: Mapped[str] = mapped_column(String(60), default="")
    action: Mapped[str] = mapped_column(String(60))
    resource_type: Mapped[str] = mapped_column(String(40), default="")
    resource_id: Mapped[str] = mapped_column(String(60), default="")
    outcome: Mapped[str] = mapped_column(String(10), default="success")  # success | denied | failure
    details_json: Mapped[str] = mapped_column(Text, default="{}")

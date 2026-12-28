"""Insurance providers, required documents and verification requests."""
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.clock import now
from app.database.base import Base


class InsuranceProvider(Base):
    __tablename__ = "insurance_providers"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(20), unique=True)
    name: Mapped[str] = mapped_column(String(120), unique=True)
    cashless_supported: Mapped[bool] = mapped_column(Boolean, default=True)
    helpline: Mapped[str] = mapped_column(String(40), default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    documents: Mapped[list["RequiredDocument"]] = relationship(back_populates="provider")


class RequiredDocument(Base):
    __tablename__ = "insurance_required_documents"

    id: Mapped[int] = mapped_column(primary_key=True)
    provider_id: Mapped[int] = mapped_column(ForeignKey("insurance_providers.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(String(240), default="")
    mandatory: Mapped[bool] = mapped_column(Boolean, default=True)

    provider: Mapped[InsuranceProvider] = relationship(back_populates="documents")


class InsuranceVerificationRequest(Base):
    __tablename__ = "insurance_verification_requests"
    __table_args__ = (Index("ix_ivr_patient", "patient_id", "status"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    reference: Mapped[str] = mapped_column(String(20), unique=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"))
    provider_id: Mapped[int] = mapped_column(ForeignKey("insurance_providers.id"))
    member_id_last4: Mapped[str] = mapped_column(String(4))
    member_id_hash: Mapped[str] = mapped_column(String(64))
    # eligible | not_eligible | pending_review | documents_missing | staff_review | staff_verified | staff_rejected | verified
    status: Mapped[str] = mapped_column(String(20), default="pending_review")
    gateway_reference: Mapped[str | None] = mapped_column(String(40), nullable=True)
    coverage_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    missing_documents_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    approval_id: Mapped[int | None] = mapped_column(ForeignKey("human_approvals.id"), nullable=True)
    session_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)

    provider: Mapped[InsuranceProvider] = relationship()

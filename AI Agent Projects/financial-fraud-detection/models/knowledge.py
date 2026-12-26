"""Knowledge base documents and versions.

Only the APPROVED version pointed to by ``current_version`` is retrievable. A new upload is a
DRAFT until a knowledge manager approves it; approving archives the previously current version.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from models.enums import DocumentApprovalStatus, DocumentCategory, DocumentStatus, RoleName
from models.types import UTCDateTime, str_enum


class KnowledgeDocument(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "knowledge_documents"

    title: Mapped[str] = mapped_column(String(255))
    category: Mapped[DocumentCategory] = mapped_column(str_enum(DocumentCategory), index=True)
    description: Mapped[str] = mapped_column(Text, default="")
    # Roles allowed to retrieve this document (metadata-based access control).
    allowed_roles: Mapped[list[str]] = mapped_column(
        JSON, default=lambda: [r.value for r in RoleName]
    )
    # Version number that retrieval uses; 0 until a version is approved.
    current_version: Mapped[int] = mapped_column(Integer, default=0)
    owner_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    versions: Mapped[list[DocumentVersion]] = relationship(
        back_populates="document", cascade="all, delete-orphan", order_by="DocumentVersion.version"
    )


class DocumentVersion(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "document_versions"
    __table_args__ = (UniqueConstraint("document_id", "version", name="uq_document_version"),)

    document_id: Mapped[str] = mapped_column(ForeignKey("knowledge_documents.id", ondelete="CASCADE"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    filename: Mapped[str] = mapped_column(String(255))
    mime_type: Mapped[str] = mapped_column(String(128))
    file_size: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    storage_path: Mapped[str] = mapped_column(String(512))
    processing_status: Mapped[DocumentStatus] = mapped_column(
        str_enum(DocumentStatus), default=DocumentStatus.UPLOADED
    )
    approval_status: Mapped[DocumentApprovalStatus] = mapped_column(
        str_enum(DocumentApprovalStatus), default=DocumentApprovalStatus.DRAFT, index=True
    )
    approved_by_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    chunk_count: Mapped[int] = mapped_column(Integer, default=0)
    extra_metadata: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    uploaded_by_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    review_comment: Mapped[str] = mapped_column(Text, default="", server_default="")
    # Embedding model the chunks were indexed with (re-index is required when it changes).
    embedding_model: Mapped[str] = mapped_column(String(128), default="", server_default="")

    document: Mapped[KnowledgeDocument] = relationship(back_populates="versions")

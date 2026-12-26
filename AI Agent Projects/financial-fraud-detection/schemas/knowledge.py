from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from models.enums import DocumentApprovalStatus, DocumentCategory, DocumentStatus, RoleName


class VersionRead(BaseModel):
    id: str
    version: int
    filename: str
    mime_type: str
    file_size: int
    sha256: str
    processing_status: DocumentStatus
    approval_status: DocumentApprovalStatus
    chunk_count: int
    embedding_model: str
    injection_flags: list[str]
    page_count: int | None
    error: str | None
    uploaded_by_id: str | None
    approved_by_id: str | None
    approved_at: datetime | None
    review_comment: str
    created_at: datetime


class DocumentRead(BaseModel):
    id: str
    title: str
    category: DocumentCategory
    description: str
    allowed_roles: list[str]
    current_version: int
    created_at: datetime
    updated_at: datetime
    versions: list[VersionRead] = Field(default_factory=list)


class DocumentUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str | None = Field(default=None, min_length=3, max_length=255)
    category: DocumentCategory | None = None
    description: str | None = Field(default=None, max_length=2000)
    allowed_roles: list[RoleName] | None = Field(default=None, min_length=1, max_length=4)


class ReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    comment: str = Field(default="", max_length=1000)


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=2, max_length=1000)
    categories: list[DocumentCategory] = Field(default_factory=list, max_length=8)
    top_k: int = Field(default=5, ge=1, le=20)


class Citation(BaseModel):
    source_id: str  # S1, S2, ... as referenced in answers
    document_id: str
    title: str
    category: DocumentCategory
    version: int
    page: int | None
    heading: str
    chunk_index: int
    score: float
    vector_score: float
    text: str
    injection_flags: list[str]


class SearchResponse(BaseModel):
    query_chars: int
    embedding_model: str
    results: list[Citation]


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=3, max_length=1000)
    categories: list[DocumentCategory] = Field(default_factory=list, max_length=8)
    top_k: int = Field(default=5, ge=1, le=10)


class AskResponse(BaseModel):
    answer: str
    insufficient_context: bool
    citations: list[Citation]
    provider: str | None
    model: str | None
    is_mock: bool
    warnings: list[str]


class KnowledgeStatus(BaseModel):
    embedding_model: str
    collection: str
    indexed_chunks: int
    documents: int
    versions_by_status: dict[str, int]
    versions_needing_reindex: int

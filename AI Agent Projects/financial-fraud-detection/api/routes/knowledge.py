"""Knowledge base: search and cited answers (knowledge:read); documents, versions, approval and
indexing (knowledge:manage, ADMIN)."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, Path, Response, UploadFile, status

from api.deps import KnowledgeServiceDep, require
from models.enums import DocumentCategory, RoleName
from schemas.knowledge import (
    AskRequest,
    AskResponse,
    DocumentRead,
    DocumentUpdate,
    KnowledgeStatus,
    ReviewRequest,
    SearchRequest,
    SearchResponse,
    VersionRead,
)
from security.permissions import P
from security.principal import Principal
from services.errors import BusinessRuleError
from services.knowledge_service import document_view, version_view

router = APIRouter(prefix="/knowledge", tags=["knowledge"])
Reader = Annotated[Principal, Depends(require(P.KNOWLEDGE_READ))]
Manager = Annotated[Principal, Depends(require(P.KNOWLEDGE_MANAGE))]
Uuid = Annotated[str, Path(min_length=36, max_length=36, pattern=r"^[0-9a-f\-]{36}$")]


def _read_upload(file: UploadFile, max_mb: int) -> bytes:
    data = file.file.read(max_mb * 1024 * 1024 + 1)  # bounded read: never loads more than the limit + 1 byte
    if len(data) > max_mb * 1024 * 1024:
        raise BusinessRuleError(f"File is larger than {max_mb} MB")
    return data


@router.get("/status", response_model=KnowledgeStatus)
def knowledge_status(user: Reader, service: KnowledgeServiceDep) -> KnowledgeStatus:
    return KnowledgeStatus(**service.status())


@router.post("/search", response_model=SearchResponse)
def search(body: SearchRequest, user: Reader, service: KnowledgeServiceDep) -> SearchResponse:
    results = service.search(user, body.query, categories=body.categories, top_k=body.top_k)
    return SearchResponse(query_chars=len(body.query), embedding_model=service.index.embedder.identifier,
                          results=results)


@router.post("/ask", response_model=AskResponse)
def ask(body: AskRequest, user: Reader, service: KnowledgeServiceDep) -> AskResponse:
    """Answer only from approved documents the caller may read, with [S#] citations."""
    return AskResponse(**service.ask(user, body.question, categories=body.categories, top_k=body.top_k))


@router.get("/documents", response_model=list[DocumentRead])
def list_documents(admin: Manager, service: KnowledgeServiceDep) -> list[DocumentRead]:
    return [DocumentRead(**document_view(d)) for d in service.list_documents()]


@router.post("/documents", response_model=VersionRead, status_code=status.HTTP_201_CREATED)
def upload_document(
    admin: Manager,
    service: KnowledgeServiceDep,
    file: Annotated[UploadFile, File()],
    title: Annotated[str, Form(min_length=3, max_length=255)],
    category: Annotated[DocumentCategory, Form()],
    description: Annotated[str, Form(max_length=2000)] = "",
    allowed_roles: Annotated[list[RoleName] | None, Form()] = None,
) -> VersionRead:
    """Upload a new document. Version 1 starts as DRAFT and is not searchable until approved."""
    data = _read_upload(file, service.settings.rag_max_upload_mb)
    version = service.upload(admin, filename=file.filename or "upload", data=data, title=title, category=category,
                             description=description,
                             allowed_roles=[r.value for r in allowed_roles] if allowed_roles else None)
    return VersionRead(**version_view(version))


@router.get("/documents/{document_id}", response_model=DocumentRead)
def get_document(document_id: Uuid, admin: Manager, service: KnowledgeServiceDep) -> DocumentRead:
    return DocumentRead(**document_view(service.get_document(document_id)))


@router.patch("/documents/{document_id}", response_model=DocumentRead)
def update_document(document_id: Uuid, body: DocumentUpdate, admin: Manager,
                    service: KnowledgeServiceDep) -> DocumentRead:
    doc = service.update_document(admin, document_id, title=body.title, category=body.category,
                                  description=body.description,
                                  allowed_roles=[r.value for r in body.allowed_roles] if body.allowed_roles else None)
    return DocumentRead(**document_view(doc))


@router.delete("/documents/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_document(document_id: Uuid, admin: Manager, service: KnowledgeServiceDep) -> Response:
    service.delete_document(admin, document_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/documents/{document_id}/versions", response_model=VersionRead, status_code=status.HTTP_201_CREATED)
def upload_version(document_id: Uuid, admin: Manager, service: KnowledgeServiceDep,
                   file: Annotated[UploadFile, File()]) -> VersionRead:
    """New DRAFT version. The approved version keeps serving searches until this one is approved."""
    data = _read_upload(file, service.settings.rag_max_upload_mb)
    version = service.upload(admin, filename=file.filename or "upload", data=data, document_id=document_id)
    return VersionRead(**version_view(version))


@router.post("/documents/{document_id}/withdraw", response_model=DocumentRead)
def withdraw(document_id: Uuid, body: ReviewRequest, admin: Manager, service: KnowledgeServiceDep) -> DocumentRead:
    return DocumentRead(**document_view(service.withdraw(admin, document_id, body.comment)))


@router.get("/versions/{version_id}/chunks")
def version_chunks(version_id: Uuid, admin: Manager, service: KnowledgeServiceDep) -> list[dict[str, Any]]:
    return service.chunks(version_id)


@router.post("/versions/{version_id}/approve", response_model=VersionRead)
def approve(version_id: Uuid, body: ReviewRequest, admin: Manager, service: KnowledgeServiceDep) -> VersionRead:
    return VersionRead(**version_view(service.approve(admin, version_id, body.comment)))


@router.post("/versions/{version_id}/reject", response_model=VersionRead)
def reject(version_id: Uuid, body: ReviewRequest, admin: Manager, service: KnowledgeServiceDep) -> VersionRead:
    return VersionRead(**version_view(service.reject(admin, version_id, body.comment)))


@router.post("/reindex")
def reindex(admin: Manager, service: KnowledgeServiceDep) -> dict[str, Any]:
    """Re-embed versions indexed with another embedding model or that failed to index."""
    return service.reindex(admin)

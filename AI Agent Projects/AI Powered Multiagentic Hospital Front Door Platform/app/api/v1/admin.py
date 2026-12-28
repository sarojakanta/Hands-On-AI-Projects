"""Admin portal API: knowledge-base (RAG) document management. Requires ``knowledge:manage`` (admin)."""
from fastapi import APIRouter, Depends, File, Form, UploadFile
from pydantic import BaseModel, Field

from app.api.deps import orchestrator, staff_with
from app.core.config import get_settings
from app.core.errors import ValidationFailed
from app.models import Staff
from app.services.knowledge_service import KnowledgeBaseService

router = APIRouter(prefix="/admin/knowledge-base", tags=["admin"])
DOC_TYPE = "^(faq|policy)$"


class PathImport(BaseModel):
    path: str = Field(min_length=1, max_length=500)
    doc_type: str = Field("faq", pattern=DOC_TYPE)
    category: str = Field("general", max_length=60)


class UrlImport(BaseModel):
    url: str = Field(min_length=8, max_length=2000)
    doc_type: str = Field("faq", pattern=DOC_TYPE)
    category: str = Field("general", max_length=60)
    title: str | None = Field(None, max_length=150)


def _service(staff: Staff = Depends(staff_with("knowledge:manage")), orch=Depends(orchestrator)) -> KnowledgeBaseService:
    return KnowledgeBaseService(orch.mcp, staff)


@router.get("")
async def knowledge_base(svc: KnowledgeBaseService = Depends(_service)):
    """Documents with chunk counts, totals, rejected files and the allowed import folders."""
    return await svc.stats()


@router.post("/files")
async def upload_files(files: list[UploadFile] = File(...), doc_type: str = Form("faq", pattern=DOC_TYPE),
                       category: str = Form("general", max_length=60),
                       svc: KnowledgeBaseService = Depends(_service)):
    """Upload Markdown, text, HTML, PDF or Word files from the browser."""
    limit = get_settings().kb_max_file_mb * 1024 * 1024
    items = []
    for f in files:
        data = await f.read(limit + 1)  # read one byte more than allowed to detect oversize files
        items.append((f.filename or "document", data, f.content_type))
    if not items:
        raise ValidationFailed("Choose at least one file", code="KB_NO_FILES")
    return {"results": await svc.upload_files(items, doc_type, category)}


@router.post("/import-path")
async def import_path(body: PathImport, svc: KnowledgeBaseService = Depends(_service)):
    """Import a file or all supported files in a folder on the server (inside KB_IMPORT_ROOTS)."""
    return {"results": await svc.import_path(body.path, body.doc_type, body.category)}


@router.post("/import-url")
async def import_url(body: UrlImport, svc: KnowledgeBaseService = Depends(_service)):
    """Download a public web page or document and add it."""
    return {"results": await svc.import_url(body.url, body.doc_type, body.category, body.title)}


@router.delete("/documents/{filename}")
async def delete_document(filename: str, svc: KnowledgeBaseService = Depends(_service)):
    return await svc.delete(filename)


@router.post("/rebuild")
async def rebuild(svc: KnowledgeBaseService = Depends(_service)):
    """Re-index all approved documents from scratch."""
    return await svc.rebuild()

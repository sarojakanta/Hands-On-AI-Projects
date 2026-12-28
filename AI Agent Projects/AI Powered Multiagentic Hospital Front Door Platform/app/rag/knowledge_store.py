"""Admin-managed knowledge-base documents.

Runs inside the hospital MCP server, which owns the vector index, so file writes and index
updates happen in one process. Uploaded documents are stored as Markdown with front matter
in ``KB_UPLOAD_DIR``; bundled documents (``data/hospital_faqs``, ``data/hospital_policies``)
are read-only here.
"""
import hashlib
import re
from datetime import datetime
from pathlib import Path

from app.core.config import get_settings
from app.core.errors import Conflict, NotFound, ValidationFailed
from app.core.logging import get_logger
from app.guardrails.prompt_injection import is_malicious_document
from app.rag import ingestion

log = get_logger(__name__)
FILENAME_RE = re.compile(r"^[a-z0-9][a-z0-9\-]{0,70}\.md$")
ORIGINS = ("upload", "disk", "url")
_FM_UNSAFE = re.compile(r"[\r\n]+")


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug[:60].strip("-") or "document"


def _upload_dir() -> Path:
    path = get_settings().kb_upload_path
    path.mkdir(parents=True, exist_ok=True)
    return path


def _source_of(filename: str) -> str:
    root = _upload_dir()
    return (root / filename).relative_to(root.parent).as_posix()


def _fm(value: str) -> str:
    return _FM_UNSAFE.sub(" ", str(value)).replace('"', "'").strip()


def _unique_filename(base: str) -> str:
    root = _upload_dir()
    name, n = f"{base}.md", 2
    while (root / name).exists():
        name, n = f"{base}-{n}.md", n + 1
    return name


def _describe(doc_meta: dict, chunks: int, size: int | None = None) -> dict:
    return {
        "source": doc_meta["source"], "filename": Path(doc_meta["source"]).name, "title": doc_meta["title"],
        "doc_type": doc_meta["doc_type"], "category": doc_meta["category"], "origin": doc_meta["origin"],
        "uploaded_by": doc_meta.get("uploaded_by", ""), "uploaded_at": doc_meta.get("uploaded_at", ""),
        "source_ref": doc_meta.get("source_ref", ""), "chunks": chunks, "size_bytes": size,
        "deletable": doc_meta["origin"] != "bundled",
    }


def add_document(title: str, text: str, doc_type: str, category: str, origin: str, source_ref: str,
                 uploaded_by: str) -> dict:
    """Validate, store and index one document. Returns its description including the chunk count."""
    s = get_settings()
    if doc_type not in ingestion.DOC_TYPES:
        raise ValidationFailed("Document type must be 'faq' or 'policy'", code="KB_INVALID_TYPE")
    if origin not in ORIGINS:
        raise ValidationFailed("Unknown origin", code="KB_INVALID_ORIGIN")
    text = (text or "").strip()
    if len(text) < 40:
        raise ValidationFailed("The document has no usable text", code="KB_NO_TEXT")
    if len(text) > s.kb_max_text_chars:
        raise ValidationFailed(f"The document is too large (over {s.kb_max_text_chars:,} characters of text)",
                               code="KB_TOO_LARGE")
    title = _fm(title)[:150] or "Untitled document"
    if not text.lstrip().startswith("#"):
        text = f"# {title}\n\n{text}"
    if is_malicious_document(text):
        log.warning("Rejected knowledge upload %r: instruction-like content", title)
        raise ValidationFailed("The document contains instruction-like text (possible prompt injection) and was "
                               "not added", code="KB_PROMPT_INJECTION")
    digest = hashlib.sha256(text.encode()).hexdigest()
    docs, _ = ingestion.load_documents()
    for d in docs:
        if d.metadata["body_sha256"] == digest:
            raise Conflict(f"The same content is already in the knowledge base as '{d.metadata['title']}'",
                           code="KB_DUPLICATE", details={"existing": d.metadata["source"]})
    filename = _unique_filename(slugify(title))
    front = "\n".join([
        "---", f"title: {title}", f"doc_type: {doc_type}", f"category: {_fm(category)[:60] or 'general'}",
        "approved: true", 'version: "1.0"', f"origin: {origin}", f"source_ref: {_fm(source_ref)[:300]}",
        f"uploaded_by: {_fm(uploaded_by)[:120]}", f"uploaded_at: {datetime.now().replace(microsecond=0).isoformat()}",
        "---", ""])
    path = _upload_dir() / filename
    path.write_text(front + text + "\n", encoding="utf-8")
    source = _source_of(filename)
    try:
        chunks = ingestion.index_source(source)
    except ValueError as exc:  # rejected by the ingestion validator
        path.unlink(missing_ok=True)
        raise ValidationFailed(f"The document was rejected: {exc}", code="KB_REJECTED") from exc
    meta = next(d.metadata for d in ingestion.load_documents()[0] if d.metadata["source"] == source)
    return _describe(meta, chunks, path.stat().st_size)


def delete_document(filename: str) -> dict:
    if not FILENAME_RE.fullmatch(filename or ""):
        raise ValidationFailed("Invalid document name", code="KB_INVALID_NAME")
    path = _upload_dir() / filename
    if not path.is_file():
        raise NotFound("Document not found (bundled documents cannot be deleted here)", code="KB_NOT_FOUND")
    source = _source_of(filename)
    path.unlink()
    ingestion.remove_source(source)
    return {"deleted": source}


def stats() -> dict:
    docs, rejected = ingestion.load_documents()
    counts = ingestion.chunk_counts()
    root = get_settings().kb_upload_path
    items = []
    for d in docs:
        size = None
        for base in (root.parent, ingestion.DATA_DIR):  # uploads live under KB_UPLOAD_DIR, bundled under data/
            p = base / d.metadata["source"]
            if p.is_file():
                size = p.stat().st_size
                break
        items.append(_describe(d.metadata, counts.get(d.metadata["source"], 0), size))
    items.sort(key=lambda x: (x["origin"] == "bundled", x["title"].lower()))
    return {
        "documents": items,
        "rejected": [{"source": s, "reason": r} for s, r in rejected],
        "totals": {"documents": len(items), "chunks": sum(counts.values()),
                   "faq": sum(1 for i in items if i["doc_type"] == "faq"),
                   "policy": sum(1 for i in items if i["doc_type"] == "policy"),
                   "uploaded": sum(1 for i in items if i["origin"] != "bundled"),
                   "unindexed": sum(1 for i in items if i["chunks"] == 0)},
        "import_roots": [str(p) for p in get_settings().kb_import_paths],
    }


def rebuild() -> dict:
    report = ingestion.ingest(force=True)
    return {"documents": report.indexed_documents, "chunks": report.chunks,
            "rejected": [{"source": s, "reason": r} for s, r in report.rejected]}

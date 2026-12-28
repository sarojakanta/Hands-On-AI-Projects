"""Hospital knowledge-base ingestion: load, validate, chunk, embed, index.

Source validation (RAG supply-chain control). A document is indexed only if:
* it lives under ``data/hospital_faqs`` or ``data/hospital_policies`` (path traversal and symlinks rejected),
* it is a ``.md`` or ``.txt`` file with front matter containing ``approved: true``,
* it contains no prompt-injection style instructions.
Everything else is reported as *rejected* and never reaches the vector store.
"""
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from langchain_chroma import Chroma
from langchain_core.documents import Document
from langchain_text_splitters import MarkdownHeaderTextSplitter, RecursiveCharacterTextSplitter

from app.core.config import DATA_DIR, get_settings
from app.core.logging import get_logger
from app.guardrails.prompt_injection import is_malicious_document
from app.rag.embeddings import get_embeddings

log = get_logger(__name__)

COLLECTION = "hospital_kb"
#: Documents shipped with the application.
SOURCE_DIRS = {"faq": DATA_DIR / "hospital_faqs", "policy": DATA_DIR / "hospital_policies"}
ALLOWED_SUFFIXES = {".md", ".txt"}
DOC_TYPES = ("faq", "policy")


def source_dirs() -> dict[str, Path]:
    """Bundled folders plus the admin upload folder (its documents declare their own ``doc_type``)."""
    return {**SOURCE_DIRS, "upload": get_settings().kb_upload_path}
_FRONT_MATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)


@dataclass
class IngestionReport:
    indexed_documents: int = 0
    chunks: int = 0
    rejected: list[tuple[str, str]] = field(default_factory=list)
    skipped_unchanged: bool = False


def parse_front_matter(raw: str) -> tuple[dict[str, str], str]:
    """Parse a minimal ``key: value`` YAML front matter block."""
    m = _FRONT_MATTER.match(raw)
    if not m:
        return {}, raw
    meta: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            meta[k.strip()] = v.strip().strip('"').strip("'")
    return meta, raw[m.end():]


def load_documents(dirs: dict[str, Path] | None = None) -> tuple[list[Document], list[tuple[str, str]]]:
    """Return (validated documents, rejections) with extracted text and metadata."""
    docs: list[Document] = []
    rejected: list[tuple[str, str]] = []
    for folder_type, root in (dirs or source_dirs()).items():
        root_resolved = root.resolve()
        if not root_resolved.exists():
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(root.parent).as_posix()
            if path.is_symlink() or not path.resolve().is_relative_to(root_resolved):
                rejected.append((rel, "outside_source_dir"))
                continue
            if path.suffix.lower() not in ALLOWED_SUFFIXES:
                rejected.append((rel, "unsupported_type"))
                continue
            raw = path.read_text(encoding="utf-8-sig")
            meta, body = parse_front_matter(raw)
            if meta.get("approved", "").lower() != "true":
                rejected.append((rel, "not_approved"))
                continue
            if is_malicious_document(body):
                log.warning("Quarantined document %s: instruction-like content", rel)
                rejected.append((rel, "prompt_injection_suspected"))
                continue
            doc_type = meta.get("doc_type", "faq") if folder_type == "upload" else folder_type
            if doc_type not in DOC_TYPES:
                rejected.append((rel, "invalid_doc_type"))
                continue
            docs.append(Document(page_content=body.strip(), metadata={
                "source": rel,
                "title": meta.get("title", path.stem.replace("_", " ").title()),
                "doc_type": doc_type,
                "category": meta.get("category", "general"),
                "version": meta.get("version", "1.0"),
                "approved": True,
                "origin": meta.get("origin", "upload") if folder_type == "upload" else "bundled",
                "uploaded_by": meta.get("uploaded_by", ""),
                "uploaded_at": meta.get("uploaded_at", ""),
                "source_ref": meta.get("source_ref", ""),
                "body_sha256": hashlib.sha256(body.strip().encode()).hexdigest(),
                "content_hash": hashlib.sha256(raw.encode()).hexdigest()[:16],
            }))
    return docs, rejected


def chunk_documents(docs: list[Document], chunk_size: int = 700, overlap: int = 80) -> list[Document]:
    """Split by Markdown section first, then by size. Each chunk is prefixed with its title/section."""
    header_splitter = MarkdownHeaderTextSplitter([("#", "h1"), ("##", "section")], strip_headers=True)
    size_splitter = RecursiveCharacterTextSplitter(chunk_size=chunk_size, chunk_overlap=overlap)
    chunks: list[Document] = []
    for doc in docs:
        for part in header_splitter.split_text(doc.page_content):
            section = part.metadata.get("section") or part.metadata.get("h1") or doc.metadata["title"]
            for i, piece in enumerate(size_splitter.split_text(part.page_content)):
                meta = {**doc.metadata, "section": section, "chunk": i}
                chunks.append(Document(page_content=f"{doc.metadata['title']} / {section}\n{piece}", metadata=meta))
    return chunks


def _manifest_path() -> Path:
    return get_settings().chroma_path / "manifest.json"


def _fingerprint(docs: list[Document]) -> str:
    h = hashlib.sha256(get_settings().embedding_model.encode())
    for d in sorted(docs, key=lambda d: d.metadata["source"]):
        h.update((d.metadata["source"] + d.metadata["content_hash"]).encode())
    return h.hexdigest()


def get_vectorstore() -> Chroma:
    persist = get_settings().chroma_path
    persist.mkdir(parents=True, exist_ok=True)
    return Chroma(
        collection_name=COLLECTION,
        embedding_function=get_embeddings(),
        persist_directory=str(persist),
        collection_metadata={"hnsw:space": "cosine"},
    )


def _chunk_ids(chunks: list[Document]) -> list[str]:
    return [f"{c.metadata['source']}::{c.metadata['section']}::{c.metadata['chunk']}" for c in chunks]


def write_manifest(docs: list[Document], chunk_count: int) -> None:
    manifest = _manifest_path()
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"fingerprint": _fingerprint(docs), "chunks": chunk_count}))


def index_source(source: str) -> int:
    """(Re)index one document without touching the others. Returns its chunk count."""
    docs, rejected = load_documents()
    doc = next((d for d in docs if d.metadata["source"] == source), None)
    if doc is None:
        reason = dict(rejected).get(source, "not_found")
        raise ValueError(reason)
    store = get_vectorstore()
    store.delete(where={"source": source})
    chunks = chunk_documents([doc])
    if chunks:
        store.add_documents(chunks, ids=_chunk_ids(chunks))
    write_manifest(docs, store._collection.count())
    log.info("Indexed %s: %d chunks", source, len(chunks))
    return len(chunks)


def remove_source(source: str) -> None:
    """Remove a document's chunks from the index (the file must already be deleted)."""
    store = get_vectorstore()
    store.delete(where={"source": source})
    docs, _ = load_documents()
    write_manifest(docs, store._collection.count())


def chunk_counts() -> dict[str, int]:
    """Number of indexed chunks per source document."""
    data = get_vectorstore()._collection.get(include=["metadatas"])
    counts: dict[str, int] = {}
    for meta in data.get("metadatas") or []:
        if meta and meta.get("source"):
            counts[meta["source"]] = counts.get(meta["source"], 0) + 1
    return counts


def ingest(force: bool = False) -> IngestionReport:
    """Build (or refresh) the vector index. A no-op when sources are unchanged."""
    docs, rejected = load_documents()
    report = IngestionReport(rejected=rejected)
    fingerprint = _fingerprint(docs)
    manifest = _manifest_path()
    if not force and manifest.exists():
        try:
            if json.loads(manifest.read_text())["fingerprint"] == fingerprint:
                report.skipped_unchanged = True
                report.indexed_documents = len(docs)
                return report
        except (ValueError, KeyError):
            pass
    chunks = chunk_documents(docs)
    store = get_vectorstore()
    try:
        store.delete_collection()
    except Exception:  # collection may not exist yet
        pass
    store = get_vectorstore()
    if chunks:
        store.add_documents(chunks, ids=_chunk_ids(chunks))
    write_manifest(docs, len(chunks))
    report.indexed_documents, report.chunks = len(docs), len(chunks)
    log.info("Indexed %d documents into %d chunks (%d rejected)", len(docs), len(chunks), len(rejected))
    return report


if __name__ == "__main__":  # python -m app.rag.ingestion
    rep = ingest(force=True)
    print(f"Indexed {rep.indexed_documents} documents, {rep.chunks} chunks; rejected: {rep.rejected}")

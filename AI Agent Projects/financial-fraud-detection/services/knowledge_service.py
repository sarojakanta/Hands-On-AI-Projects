"""Knowledge base: upload, versioning, approval, access-controlled retrieval and cited answers.

Consistency between the database and ChromaDB:
- The database is the source of truth for approval, current version and allowed roles.
- Chroma metadata mirrors it so filtering happens before ranking, but every search hit is
  re-checked against the database. A chunk left behind by a failed write can therefore never
  be returned to someone who should not see it.

Retrieved text is untrusted data: it is wrapped with random-tag delimiters before reaching an
LLM, injection-like phrases are flagged at upload and at answer time, and documents with flags
need an explicit review comment to be approved.
"""

from __future__ import annotations

import hashlib
import re
import shutil
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.logging_config import get_logger
from llm.guardrails import UNTRUSTED_NOTICE, scan_for_injection, wrap_untrusted
from llm.manager import LLMManager
from llm.types import ChatMessage, LLMError, LLMRequest
from models.enums import DocumentApprovalStatus, DocumentCategory, DocumentStatus, RoleName
from models.knowledge import DocumentVersion, KnowledgeDocument
from rag.chunking import chunk_sections
from rag.embeddings import EmbeddingError
from rag.extract import DocumentValidationError, ExtractedDocument, Section, extract
from rag.index import KnowledgeIndex
from rag.store import ROLE_PREFIX, role_flags
from security.audit import AuditAction, AuditService
from security.permissions import P
from security.principal import Principal
from services.errors import (
    BusinessRuleError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ServiceUnavailableError,
)

logger = get_logger(__name__)
DEFAULT_ALLOWED_ROLES = [RoleName.ADMIN.value, RoleName.FRAUD_ANALYST.value, RoleName.INVESTIGATOR.value]
_STOPWORDS = {"the", "and", "for", "with", "that", "this", "from", "are", "was", "what", "when", "how", "which",
              "who", "does", "should", "must", "can", "our", "any", "all", "not", "but", "into", "about"}


def _utcnow() -> datetime:
    return datetime.now(UTC)


def safe_filename(name: str) -> str:
    """Display name only. Files are stored under generated paths, never under this name."""
    base = re.split(r"[\\/]", name)[-1]
    base = re.sub(r"[^A-Za-z0-9._ \-]", "_", base).strip(" .") or "upload"
    return base[:120]


class KnowledgeAnswer(BaseModel):
    answer: str = Field(max_length=6000)
    cited_sources: list[str] = Field(default_factory=list, max_length=20)
    insufficient_context: bool = False


# Layout chosen by testing against llama3.1 8B: sources first, question last, plain field
# instructions and an example. A rules-only prompt made it return the field name as the answer.
ANSWER_SYSTEM_PROMPT = (
    "You are an assistant for bank fraud analysts. Answer using only the numbered sources.\n"
    "Write the answer as normal sentences in the 'answer' field and cite sources inline like [S1].\n"
    "Quote numbers, time limits and thresholds exactly as the sources state them.\n"
    "List the source ids you used in 'cited_sources'. Set 'insufficient_context' to true only if the sources "
    "do not answer the question, and then say what is missing.\n"
    "Never invent policies, thresholds, deadlines or regulatory requirements. You cannot take actions such as "
    "blocking, freezing or approving; describe what the policy says instead.\n"
    'Example output: {"answer": "Alerts must be reviewed within 2 days [S1].", "cited_sources": ["S1"], '
    '"insufficient_context": false}\n' + UNTRUSTED_NOTICE
)


class KnowledgeService:
    def __init__(self, session: Session, settings: Settings, index: KnowledgeIndex, llm: LLMManager | None = None,
                 clock: Callable[[], datetime] = _utcnow) -> None:
        self.session = session
        self.settings = settings
        self.index = index
        self.llm = llm
        self.clock = clock
        self.audit = AuditService(session)

    # ------------------------------------------------------------ helpers
    def _doc(self, document_id: str) -> KnowledgeDocument:
        doc = self.session.get(KnowledgeDocument, document_id)
        if doc is None:
            raise NotFoundError("Document", document_id)
        return doc

    def _version(self, version_id: str) -> DocumentVersion:
        version = self.session.get(DocumentVersion, version_id)
        if version is None:
            raise NotFoundError("Document version", version_id)
        return version

    @staticmethod
    def _actor_id(actor: Principal | None) -> str | None:
        return actor.user_id if actor else None

    def _audit(self, action: AuditAction, actor: Principal | None, entity_type: str, entity_id: str,
               details: dict[str, Any]) -> None:
        self.audit.record(action, actor_type="USER" if actor else "SYSTEM", actor_id=self._actor_id(actor),
                          entity_type=entity_type, entity_id=entity_id, details=details)

    def _file_path(self, version: DocumentVersion) -> Path:
        path = (self.settings.data_dir / version.storage_path).resolve()
        if not path.is_relative_to(self.settings.uploads_dir.resolve()):
            raise BusinessRuleError("Stored file path is outside the uploads directory")
        return path

    @staticmethod
    def _chunk_meta(doc: KnowledgeDocument, version: DocumentVersion, *, approved: bool, current: bool,
                    embedder: str) -> dict[str, Any]:
        return {"document_id": doc.id, "version_id": version.id, "version": version.version, "title": doc.title[:200],
                "category": doc.category.value, "approved": approved, "is_current": current, "embedder": embedder,
                **role_flags(doc.allowed_roles)}

    # ------------------------------------------------------------ indexing
    def _index_version(self, doc: KnowledgeDocument, version: DocumentVersion, sections: list[Section]) -> None:
        """Chunk, embed and store. Failures leave the version FAILED with a readable error."""
        embedder = self.index.embedder
        chunks = chunk_sections(sections, max_chars=self.settings.rag_chunk_chars,
                                overlap=self.settings.rag_chunk_overlap)
        if not chunks:
            version.processing_status, version.error = DocumentStatus.FAILED, "No text chunks produced"
            return
        approved = version.approval_status == DocumentApprovalStatus.APPROVED
        current = approved and doc.current_version == version.version
        base = self._chunk_meta(doc, version, approved=approved, current=current, embedder=embedder.identifier)
        try:
            vectors = embedder.embed([c.text for c in chunks])
            store = self.index.store
            store.delete_where({"version_id": version.id})
            metas = []
            for c in chunks:
                flags = scan_for_injection(c.text).flags
                metas.append({**base, "chunk_index": c.index, "page": c.page if c.page is not None else -1,
                              "heading": c.heading[:200], "injection": ",".join(flags)})
            store.upsert([f"{version.id}:{c.index}" for c in chunks], vectors, [c.text for c in chunks], metas)
        except EmbeddingError as exc:
            logger.warning("Embedding failed", extra={"version_id": version.id, "error": str(exc)})
            version.processing_status, version.error = DocumentStatus.FAILED, str(exc)
            return
        version.processing_status = DocumentStatus.INDEXED
        version.chunk_count = len(chunks)
        version.embedding_model = embedder.identifier
        version.error = None

    def _extract(self, filename: str, data: bytes) -> ExtractedDocument:
        try:
            return extract(filename, data, max_bytes=self.settings.rag_max_upload_mb * 1024 * 1024)
        except DocumentValidationError as exc:
            raise BusinessRuleError(str(exc)) from exc

    # ------------------------------------------------------------- upload
    def upload(self, actor: Principal | None, *, filename: str, data: bytes, title: str | None = None,
               category: DocumentCategory | None = None, description: str = "",
               allowed_roles: list[str] | None = None, document_id: str | None = None) -> DocumentVersion:
        extracted = self._extract(filename, data)
        digest = hashlib.sha256(data).hexdigest()
        duplicate = self.session.execute(
            select(DocumentVersion, KnowledgeDocument).join(KnowledgeDocument)
            .where(DocumentVersion.sha256 == digest,
                   DocumentVersion.approval_status != DocumentApprovalStatus.REJECTED)).first()
        if duplicate is not None:
            v, d = duplicate
            raise ConflictError(f"An identical file is already stored as '{d.title}' version {v.version}")

        if document_id is not None:
            doc = self._doc(document_id)
        else:
            if not title or category is None:
                raise BusinessRuleError("title and category are required for a new document")
            roles = sorted(set(allowed_roles or DEFAULT_ALLOWED_ROLES))
            doc = KnowledgeDocument(title=title.strip()[:255], category=category, description=description[:2000],
                                    allowed_roles=roles, current_version=0, owner_id=self._actor_id(actor))
            self.session.add(doc)
            self.session.flush()

        number = int(self.session.scalar(select(func.coalesce(func.max(DocumentVersion.version), 0))
                                         .where(DocumentVersion.document_id == doc.id)) or 0) + 1
        relative = Path("uploads") / doc.id / f"v{number}{extracted.extension}"
        target = (self.settings.data_dir / relative).resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

        flags = scan_for_injection(" ".join(s.text for s in extracted.sections)).flags
        version = DocumentVersion(
            document_id=doc.id, version=number, filename=safe_filename(filename), mime_type=extracted.mime_type,
            file_size=len(data), sha256=digest, storage_path=relative.as_posix(),
            processing_status=DocumentStatus.PROCESSING, approval_status=DocumentApprovalStatus.DRAFT,
            uploaded_by_id=self._actor_id(actor), chunk_count=0,
            extra_metadata={"page_count": extracted.page_count, "char_count": extracted.char_count,
                            "injection_flags": flags},
        )
        self.session.add(version)
        self.session.flush()
        self._index_version(doc, version, extracted.sections)
        doc.updated_at = self.clock()
        self.session.flush()
        self._audit(AuditAction.KNOWLEDGE_UPLOADED, actor, "DOCUMENT_VERSION", version.id,
                    {"document_id": doc.id, "version": number, "sha256": digest, "status": version.processing_status,
                     "chunks": version.chunk_count, "injection_flags": flags})
        return version

    # ------------------------------------------------------------- review
    def approve(self, actor: Principal | None, version_id: str, comment: str = "") -> DocumentVersion:
        version = self._version(version_id)
        doc = version.document
        if version.approval_status != DocumentApprovalStatus.DRAFT:
            raise BusinessRuleError(f"Only DRAFT versions can be approved (this one is {version.approval_status})")
        if version.processing_status != DocumentStatus.INDEXED:
            raise BusinessRuleError("Only successfully indexed versions can be approved; re-index it first")
        if version.embedding_model != self.index.embedder.identifier:
            raise BusinessRuleError("Version was indexed with a different embedding model; re-index it first")
        if (self.settings.rag_require_separate_approver and actor is not None
                and version.uploaded_by_id == actor.user_id):
            raise BusinessRuleError("The uploader cannot approve their own document (four-eyes rule)")
        flags = (version.extra_metadata or {}).get("injection_flags") or []
        if flags and len(comment.strip()) < 10:
            raise BusinessRuleError(f"This document contains instruction-like text ({', '.join(flags)}). Approving it "
                                    "requires a review comment of at least 10 characters")

        previous = None
        if doc.current_version:
            previous = self.session.scalar(select(DocumentVersion).where(
                DocumentVersion.document_id == doc.id, DocumentVersion.version == doc.current_version))
        if previous is not None:
            previous.approval_status = DocumentApprovalStatus.ARCHIVED
        version.approval_status = DocumentApprovalStatus.APPROVED
        version.approved_by_id = self._actor_id(actor)
        version.approved_at = self.clock()
        version.review_comment = comment.strip()[:1000]
        doc.current_version = version.version
        doc.updated_at = self.clock()
        self.session.flush()

        store = self.index.store
        if previous is not None:
            store.update_metadata_where({"version_id": previous.id}, {"approved": False, "is_current": False})
        store.update_metadata_where({"version_id": version.id}, {"approved": True, "is_current": True})
        self._audit(AuditAction.KNOWLEDGE_APPROVED, actor, "DOCUMENT_VERSION", version.id,
                    {"document_id": doc.id, "version": version.version, "archived_version":
                     previous.version if previous else None, "comment": comment.strip()[:300],
                     "injection_flags": flags})
        return version

    def reject(self, actor: Principal | None, version_id: str, comment: str) -> DocumentVersion:
        version = self._version(version_id)
        if version.approval_status != DocumentApprovalStatus.DRAFT:
            raise BusinessRuleError("Only DRAFT versions can be rejected")
        if len(comment.strip()) < 5:
            raise BusinessRuleError("A rejection comment of at least 5 characters is required")
        version.approval_status = DocumentApprovalStatus.REJECTED
        version.review_comment = comment.strip()[:1000]
        self.session.flush()
        self.index.store.delete_where({"version_id": version.id})
        self._audit(AuditAction.KNOWLEDGE_REJECTED, actor, "DOCUMENT_VERSION", version.id,
                    {"document_id": version.document_id, "version": version.version, "comment": comment.strip()[:300]})
        return version

    def withdraw(self, actor: Principal | None, document_id: str, comment: str) -> KnowledgeDocument:
        """Take the current version out of retrieval without uploading a replacement."""
        doc = self._doc(document_id)
        if not doc.current_version:
            raise BusinessRuleError("Document has no approved version to withdraw")
        if len(comment.strip()) < 5:
            raise BusinessRuleError("A comment of at least 5 characters is required")
        current = self.session.scalar(select(DocumentVersion).where(
            DocumentVersion.document_id == doc.id, DocumentVersion.version == doc.current_version))
        if current is not None:
            current.approval_status = DocumentApprovalStatus.ARCHIVED
            self.index.store.update_metadata_where({"version_id": current.id}, {"approved": False, "is_current": False})
        withdrawn = doc.current_version
        doc.current_version = 0
        doc.updated_at = self.clock()
        self.session.flush()
        self._audit(AuditAction.KNOWLEDGE_UPDATED, actor, "DOCUMENT", doc.id,
                    {"change": "withdrawn", "version": withdrawn, "comment": comment.strip()[:300]})
        return doc

    # ---------------------------------------------------------- metadata
    def update_document(self, actor: Principal | None, document_id: str, *, title: str | None = None,
                        category: DocumentCategory | None = None, description: str | None = None,
                        allowed_roles: list[str] | None = None) -> KnowledgeDocument:
        doc = self._doc(document_id)
        before = {"title": doc.title, "category": doc.category.value, "allowed_roles": list(doc.allowed_roles)}
        if title is not None:
            doc.title = title.strip()[:255]
        if category is not None:
            doc.category = category
        if description is not None:
            doc.description = description[:2000]
        if allowed_roles is not None:
            doc.allowed_roles = sorted(set(allowed_roles))
        doc.updated_at = self.clock()
        self.session.flush()
        self.index.store.update_metadata_where(
            {"document_id": doc.id}, {"title": doc.title[:200], "category": doc.category.value,
                                      **role_flags(doc.allowed_roles)}, drop_prefix=ROLE_PREFIX)
        self._audit(AuditAction.KNOWLEDGE_UPDATED, actor, "DOCUMENT", doc.id,
                    {"before": before, "after": {"title": doc.title, "category": doc.category.value,
                                                 "allowed_roles": doc.allowed_roles}})
        return doc

    def delete_document(self, actor: Principal | None, document_id: str) -> None:
        doc = self._doc(document_id)
        title = doc.title
        folder = (self.settings.uploads_dir / doc.id).resolve()
        self.session.delete(doc)
        self.session.flush()
        self.index.store.delete_where({"document_id": document_id})
        if folder.is_relative_to(self.settings.uploads_dir.resolve()) and folder.exists():
            try:
                shutil.rmtree(folder)
            except OSError:
                logger.exception("Could not delete stored files", extra={"document_id": document_id})
        self._audit(AuditAction.KNOWLEDGE_DELETED, actor, "DOCUMENT", document_id, {"title": title})

    # ------------------------------------------------------------- reads
    def list_documents(self) -> list[KnowledgeDocument]:
        return list(self.session.scalars(select(KnowledgeDocument).order_by(KnowledgeDocument.title)))

    def get_document(self, document_id: str) -> KnowledgeDocument:
        return self._doc(document_id)

    def chunks(self, version_id: str, limit: int = 200) -> list[dict[str, Any]]:
        version = self._version(version_id)
        hits = self.index.store.get_chunks({"version_id": version.id}, limit=limit)
        return sorted(({"chunk_index": h.metadata.get("chunk_index"), "page": h.metadata.get("page"),
                        "heading": h.metadata.get("heading"), "injection": h.metadata.get("injection"),
                        "text": h.text} for h in hits), key=lambda c: c["chunk_index"] or 0)

    def status(self) -> dict[str, Any]:
        embedder = self.index.embedder.identifier
        by_status = {s.value: 0 for s in DocumentApprovalStatus}
        for status, n in self.session.execute(select(DocumentVersion.approval_status, func.count())
                                              .group_by(DocumentVersion.approval_status)):
            by_status[status.value] = int(n)
        stale = self.session.scalar(select(func.count()).select_from(DocumentVersion).where(
            DocumentVersion.approval_status.in_([DocumentApprovalStatus.DRAFT, DocumentApprovalStatus.APPROVED]),
            (DocumentVersion.embedding_model != embedder)
            | (DocumentVersion.processing_status != DocumentStatus.INDEXED)))
        try:
            store = self.index.store
            collection, chunks = store.name, store.count()
        except Exception:  # vector store unavailable: report it instead of failing the page
            logger.exception("Vector store unavailable")
            collection, chunks = "unavailable", 0
        return {"embedding_model": embedder, "collection": collection, "indexed_chunks": chunks,
                "documents": int(self.session.scalar(select(func.count()).select_from(KnowledgeDocument)) or 0),
                "versions_by_status": by_status, "versions_needing_reindex": int(stale or 0)}

    def reindex(self, actor: Principal | None, version_id: str | None = None) -> dict[str, Any]:
        """Re-extract and re-embed from stored files (after an embedding-model change or a failure)."""
        identifier = self.index.embedder.identifier
        if version_id:
            versions = [self._version(version_id)]
        else:
            versions = list(self.session.scalars(select(DocumentVersion).where(
                DocumentVersion.approval_status.in_([DocumentApprovalStatus.DRAFT, DocumentApprovalStatus.APPROVED]),
                (DocumentVersion.embedding_model != identifier)
                | (DocumentVersion.processing_status != DocumentStatus.INDEXED))))
        done, failed = 0, []
        for version in versions:
            try:
                data = self._file_path(version).read_bytes()
            except OSError:
                version.processing_status, version.error = DocumentStatus.FAILED, "Stored file is missing"
                failed.append(version.id)
                continue
            extracted = self._extract(version.filename, data)
            self._index_version(version.document, version, extracted.sections)
            if version.processing_status == DocumentStatus.INDEXED:
                done += 1
            else:
                failed.append(version.id)
        self.session.flush()
        summary = {"embedding_model": identifier, "reindexed": done, "failed": failed}
        self._audit(AuditAction.KNOWLEDGE_UPDATED, actor, "KNOWLEDGE_INDEX", identifier,
                    {"change": "reindex", **summary})
        return summary

    # ------------------------------------------------------------ search
    def search(self, principal: Principal, query: str, *, categories: list[DocumentCategory] | None = None,
               top_k: int | None = None, audit: bool = True) -> list[dict[str, Any]]:
        if P.KNOWLEDGE_READ not in principal.permissions:
            raise ForbiddenError("Missing permission: knowledge:read")
        top_k = top_k or self.settings.rag_top_k
        roles = sorted(principal.roles)
        try:
            vector = self.index.embedder.embed([query])[0]
            hits = self.index.store.query(vector, roles=roles, categories=[c.value for c in categories or []],
                                          n=top_k * 3)
        except EmbeddingError as exc:
            raise ServiceUnavailableError(f"Knowledge search unavailable: {exc}") from exc

        # Defence in depth: the database decides, not the vector metadata.
        version_ids = {h.metadata.get("version_id") for h in hits}
        versions = {v.id: v for v in self.session.scalars(select(DocumentVersion).where(
            DocumentVersion.id.in_(version_ids)))} if version_ids else {}
        terms = {t for t in re.findall(r"[a-z0-9]{3,}", query.lower()) if t not in _STOPWORDS}
        results = []
        for h in hits:
            v = versions.get(h.metadata.get("version_id"))
            if v is None or v.approval_status != DocumentApprovalStatus.APPROVED:
                continue
            doc = v.document
            if doc.current_version != v.version or not set(doc.allowed_roles) & set(roles):
                continue
            if categories and doc.category not in categories:
                continue
            text_terms = set(re.findall(r"[a-z0-9]{3,}", h.text.lower()))
            lexical = len(terms & text_terms) / len(terms) if terms else 0.0
            score = round(0.8 * h.similarity + 0.2 * lexical, 4)
            if score < self.settings.rag_min_score:
                continue
            page = h.metadata.get("page")
            results.append({"document_id": doc.id, "version_id": v.id, "title": doc.title, "category": doc.category,
                            "version": v.version,
                            "page": page if isinstance(page, int) and page >= 0 else None,
                            "heading": h.metadata.get("heading") or "", "chunk_index": h.metadata.get("chunk_index"),
                            "score": score, "vector_score": round(h.similarity, 4), "text": h.text,
                            "injection_flags": [f for f in (h.metadata.get("injection") or "").split(",") if f]})
        results.sort(key=lambda r: r["score"], reverse=True)
        results = results[:top_k]
        for i, r in enumerate(results, start=1):
            r["source_id"] = f"S{i}"
        if audit:
            self._audit(AuditAction.KNOWLEDGE_SEARCHED, principal, "KNOWLEDGE", "search",
                        {"query_chars": len(query), "categories": [c.value for c in categories or []],
                         "results": [f"{r['document_id']}:v{r['version']}" for r in results]})
        return results

    # --------------------------------------------------------------- ask
    def ask(self, principal: Principal, question: str, *, categories: list[DocumentCategory] | None = None,
            top_k: int = 5) -> dict[str, Any]:
        citations = self.search(principal, question, categories=categories, top_k=top_k, audit=False)
        warnings: list[str] = []
        if not citations:
            self._audit(AuditAction.KNOWLEDGE_ASKED, principal, "KNOWLEDGE", "ask",
                        {"question_chars": len(question), "sources": [], "llm_called": False})
            return {"answer": "No approved knowledge-base content you can access matches this question.",
                    "insufficient_context": True, "citations": [], "provider": None, "model": None, "is_mock": False,
                    "warnings": ["No sources found; the LLM was not called."]}
        if self.llm is None:
            raise ServiceUnavailableError("No LLM manager configured")

        blocks = []
        for c in citations:
            location = f" p{c['page']}" if c["page"] else ""
            block, _scan = wrap_untrusted(c["text"], source=f"{c['source_id']} {c['title']} v{c['version']}{location}")
            blocks.append(f"[{c['source_id']}] {c['title']} (version {c['version']}{location})\n{block}")
            if c["injection_flags"]:
                warnings.append(f"{c['source_id']} contains instruction-like text ({', '.join(c['injection_flags'])}); "
                                "it was treated as data only")
        prompt = "Sources:\n\n" + "\n\n".join(blocks) + f"\n\nQuestion: {question}\nAnswer from the sources above."
        request = LLMRequest(system=ANSWER_SYSTEM_PROMPT, max_tokens=900, messages=(ChatMessage("user", prompt),))
        try:
            parsed, result = self.llm.structured(request, KnowledgeAnswer, scope="default", user_id=principal.user_id)
        except LLMError as exc:
            raise ServiceUnavailableError(f"LLM unavailable: {exc}") from exc

        valid_ids = {c["source_id"] for c in citations}
        mentioned = set(re.findall(r"\[(S\d+)\]", parsed.answer)) | set(parsed.cited_sources)
        unknown = sorted(mentioned - valid_ids)
        if unknown:
            warnings.append(f"The answer referred to sources that were not provided ({', '.join(unknown)}); "
                            "treat those statements as unsupported")
        used = sorted(mentioned & valid_ids, key=lambda s: int(s[1:]))
        if not used and not parsed.insufficient_context:
            warnings.append("The answer cites no provided source; verify it against the sources below")
        unsupported = unsupported_numbers(parsed.answer, [c["text"] for c in citations])
        if unsupported:
            # Small models misquote limits even with the right source in front of them.
            shown = describe_numbers(parsed.answer, unsupported)
            warnings.append(f"The answer states {', '.join(repr(n) for n in shown)}, which does not appear in "
                            "the sources. Check the figures against the sources before relying on them")
        if result.response.is_mock:
            warnings.append("Mock LLM response: configure a real model in LLM Settings for actual answers")
        self._audit(AuditAction.KNOWLEDGE_ASKED, principal, "KNOWLEDGE", "ask",
                    {"question_chars": len(question), "sources": [f"{c['document_id']}:v{c['version']}" for c in citations],
                     "cited": used, "unknown_citations": unknown, "llm_called": True,
                     "provider": result.response.provider, "model": result.response.model})
        return {"answer": parsed.answer, "insufficient_context": parsed.insufficient_context, "citations": citations,
                "provider": result.response.provider, "model": result.response.model,
                "is_mock": result.response.is_mock, "warnings": warnings}


_NUMBER_WORDS = {"one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7",
                 "eight": "8", "nine": "9", "ten": "10", "twelve": "12", "fifteen": "15", "twenty": "20",
                 "thirty": "30", "forty": "40", "fifty": "50", "sixty": "60", "ninety": "90", "hundred": "100"}
_NUMBER = re.compile(r"(?<![\w\[])(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)(?![\w\]])")


def _numbers(text: str) -> set[str]:
    words = re.sub(r"\b(" + "|".join(_NUMBER_WORDS) + r")\b", lambda m: _NUMBER_WORDS[m.group(1).lower()], text,
                   flags=re.I)
    return {m.replace(",", "") for m in _NUMBER.findall(words)}


def unsupported_numbers(answer: str, sources: list[str]) -> list[str]:
    """Numbers in the answer (ignoring [S#] citation markers) that occur in none of the sources."""
    in_sources = set().union(*(_numbers(s) for s in sources)) if sources else set()
    return sorted(_numbers(re.sub(r"\[S\d+\]", "", answer)) - in_sources, key=lambda n: float(n))


_UNIT = r"(?:\s+(?:business\s+)?(?:minutes?|hours?|days?|weeks?|months?|years?|percent|pages?))?"


def describe_numbers(answer: str, numbers: list[str]) -> list[str]:
    """'1' -> '1 hour' using the answer's own wording, for readable warnings."""
    out = []
    text = re.sub(r"\b(" + "|".join(_NUMBER_WORDS) + r")\b", lambda m: _NUMBER_WORDS[m.group(1).lower()], answer,
                  flags=re.I)
    for n in numbers:
        m = re.search(rf"(?<![\w\[]){re.escape(n)}{_UNIT}", text.replace(",", ""))
        out.append(m.group(0) if m else n)
    return out


def seed_sample_knowledge(service: KnowledgeService, folder: Path) -> dict[str, Any]:
    """Upload and approve the bundled sample documents (skips titles that already exist)."""
    import json

    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    existing = {d.title for d in service.list_documents()}
    created, skipped, failed = [], [], []
    for entry in manifest:
        if entry["title"] in existing:
            skipped.append(entry["title"])
            continue
        version = service.upload(None, filename=entry["file"], data=(folder / entry["file"]).read_bytes(),
                                 title=entry["title"], category=DocumentCategory(entry["category"]),
                                 allowed_roles=entry.get("allowed_roles"))
        if version.processing_status != DocumentStatus.INDEXED:
            failed.append({"title": entry["title"], "error": version.error})
            continue
        service.approve(None, version.id, "Sample document approved by seed-knowledge")
        created.append(entry["title"])
    return {"created": created, "skipped": skipped, "failed": failed}


def version_view(v: DocumentVersion) -> dict[str, Any]:
    meta = v.extra_metadata or {}
    return {"id": v.id, "version": v.version, "filename": v.filename, "mime_type": v.mime_type, "file_size": v.file_size,
            "sha256": v.sha256, "processing_status": v.processing_status, "approval_status": v.approval_status,
            "chunk_count": v.chunk_count, "embedding_model": v.embedding_model,
            "injection_flags": meta.get("injection_flags") or [], "page_count": meta.get("page_count"),
            "error": v.error, "uploaded_by_id": v.uploaded_by_id, "approved_by_id": v.approved_by_id,
            "approved_at": v.approved_at, "review_comment": v.review_comment or "", "created_at": v.created_at}


def document_view(doc: KnowledgeDocument) -> dict[str, Any]:
    return {"id": doc.id, "title": doc.title, "category": doc.category, "description": doc.description,
            "allowed_roles": doc.allowed_roles, "current_version": doc.current_version, "created_at": doc.created_at,
            "updated_at": doc.updated_at, "versions": [version_view(v) for v in sorted(doc.versions,
                                                                                       key=lambda x: -x.version)]}

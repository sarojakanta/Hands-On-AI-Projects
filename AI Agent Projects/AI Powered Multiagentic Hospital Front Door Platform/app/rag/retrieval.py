"""Semantic retrieval over the hospital knowledge base with confidence scoring."""
import re
from dataclasses import asdict, dataclass

from app.core.config import get_settings
from app.rag.ingestion import get_vectorstore, ingest

_STOP = {
    "what", "which", "who", "where", "when", "how", "is", "are", "the", "a", "an", "do", "does", "you", "your", "i",
    "can", "me", "my", "of", "to", "in", "at", "on", "for", "and", "or", "there", "have", "has", "about", "tell",
    "please", "hospital", "available", "any", "this", "that", "it", "be", "with", "need", "want", "know",
}


@dataclass
class RetrievedChunk:
    text: str
    source: str
    title: str
    section: str
    doc_type: str
    similarity: float
    score: float  # similarity plus a small lexical boost, capped at 1.0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class RetrievalResult:
    query: str
    chunks: list[RetrievedChunk]
    confidence: float
    sufficient: bool

    def to_dict(self) -> dict:
        return {"query": self.query, "chunks": [c.to_dict() for c in self.chunks],
                "confidence": self.confidence, "sufficient": self.sufficient}


def _keywords(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{3,}", text.lower()) if w not in _STOP}


class HospitalRetriever:
    """Searches only approved chunks. ``doc_type`` filters FAQ vs policy documents."""

    def __init__(self, min_confidence: float | None = None):
        self.min_confidence = min_confidence if min_confidence is not None else get_settings().rag_min_confidence
        self._store = None

    @property
    def store(self):
        if self._store is None:
            self._store = get_vectorstore()
        return self._store

    def ensure_index(self) -> None:
        ingest(force=False)

    def reset(self) -> None:
        """Drop the cached store handle (needed after the collection is rebuilt)."""
        self._store = None

    def search(self, query: str, doc_type: str | None = None, category: str | None = None,
               k: int | None = None) -> RetrievalResult:
        k = k or get_settings().rag_top_k
        clauses: list[dict] = [{"approved": True}]
        if doc_type:
            clauses.append({"doc_type": doc_type})
        if category:
            clauses.append({"category": category})
        where = clauses[0] if len(clauses) == 1 else {"$and": clauses}
        raw = self.store.similarity_search_with_score(query[:500], k=k + 2, filter=where)
        q_words = _keywords(query)
        chunks: list[RetrievedChunk] = []
        for doc, distance in raw:
            sim = max(0.0, 1.0 - float(distance))  # cosine distance -> similarity
            overlap = len(q_words & _keywords(doc.page_content)) / len(q_words) if q_words else 0.0
            chunks.append(RetrievedChunk(
                text=doc.page_content, source=doc.metadata["source"], title=doc.metadata["title"],
                section=doc.metadata.get("section", ""), doc_type=doc.metadata["doc_type"],
                similarity=round(sim, 4), score=round(min(1.0, sim + 0.15 * overlap), 4),
            ))
        chunks.sort(key=lambda c: c.score, reverse=True)
        chunks = chunks[:k]
        confidence = chunks[0].score if chunks else 0.0
        return RetrievalResult(query=query, chunks=chunks, confidence=confidence,
                               sufficient=bool(chunks) and chunks[0].similarity >= self.min_confidence)


_retriever: HospitalRetriever | None = None


def get_retriever() -> HospitalRetriever:
    global _retriever
    if _retriever is None:
        _retriever = HospitalRetriever()
    return _retriever

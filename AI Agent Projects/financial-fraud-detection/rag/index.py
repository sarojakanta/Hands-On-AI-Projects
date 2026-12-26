"""Process-wide holder for the embedder and vector store (created lazily on first use)."""

from __future__ import annotations

import threading

from app.config import Settings
from rag.embeddings import Embedder, build_embedder
from rag.store import VectorStore


class KnowledgeIndex:
    def __init__(self, settings: Settings, embedder: Embedder | None = None) -> None:
        self.settings = settings
        self._embedder = embedder
        self._store: VectorStore | None = None
        self._lock = threading.Lock()

    @property
    def embedder(self) -> Embedder:
        with self._lock:
            if self._embedder is None:
                self._embedder = build_embedder(self.settings.rag_embedding_provider,
                                                self.settings.rag_embedding_model,
                                                ollama_base_url=self.settings.ollama_base_url)
            return self._embedder

    @property
    def store(self) -> VectorStore:
        embedder = self.embedder
        with self._lock:
            if self._store is None:
                self._store = VectorStore(self.settings.chroma_dir, embedder.identifier,
                                          exact_search_max=self.settings.rag_exact_search_max_chunks)
            return self._store

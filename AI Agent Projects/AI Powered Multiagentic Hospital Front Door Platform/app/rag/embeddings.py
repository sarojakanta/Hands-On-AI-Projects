"""Sentence-Transformers embeddings exposed through the LangChain ``Embeddings`` interface."""
import threading

from langchain_core.embeddings import Embeddings

from app.core.config import get_settings
from app.core.logging import get_logger

log = get_logger(__name__)


class SentenceTransformerEmbeddings(Embeddings):
    """Local embedding model (no data leaves the machine). Loaded lazily and shared."""

    def __init__(self, model_name: str | None = None):
        self.model_name = model_name or get_settings().embedding_model
        self._model = None
        self._lock = threading.Lock()

    def _load(self):
        if self._model is None:
            with self._lock:
                if self._model is None:
                    from sentence_transformers import SentenceTransformer

                    log.info("Loading embedding model %s", self.model_name)
                    self._model = SentenceTransformer(self.model_name)
        return self._model

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        vectors = self._load().encode(texts, normalize_embeddings=True, show_progress_bar=False)
        return vectors.tolist()

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]


_shared: SentenceTransformerEmbeddings | None = None


def get_embeddings() -> SentenceTransformerEmbeddings:
    global _shared
    if _shared is None:
        _shared = SentenceTransformerEmbeddings()
    return _shared

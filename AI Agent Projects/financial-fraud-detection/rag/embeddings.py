"""Embedding providers: Ollama (default), Sentence Transformers, and a deterministic hash
embedder for offline tests.

The embedder's ``identifier`` (provider + model) is stored with every indexed version and on
the vector collection. Vectors from different models are not comparable, so a mismatch
blocks search until ``reindex-knowledge`` is run.
"""

from __future__ import annotations

import hashlib
import math
import re
import threading
from typing import Protocol

import httpx


class EmbeddingError(RuntimeError):
    pass


class Embedder(Protocol):
    identifier: str

    def embed(self, texts: list[str]) -> list[list[float]]: ...


def _normalise(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vector)) or 1.0
    return [v / norm for v in vector]


class OllamaEmbedder:
    def __init__(self, base_url: str, model: str, *, timeout: float = 180.0, batch_size: int = 32,
                 transport: httpx.BaseTransport | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.batch_size = batch_size
        self.transport = transport
        self.identifier = f"ollama:{model}"

    def embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        with httpx.Client(base_url=self.base_url, timeout=httpx.Timeout(self.timeout, connect=10),
                          transport=self.transport) as client:
            for start in range(0, len(texts), self.batch_size):
                batch = texts[start:start + self.batch_size]
                try:
                    r = client.post("/api/embed", json={"model": self.model, "input": batch, "keep_alive": "10m"})
                except httpx.TimeoutException as exc:
                    raise EmbeddingError("Embedding request to Ollama timed out") from exc
                except httpx.HTTPError as exc:
                    raise EmbeddingError(f"Cannot reach Ollama for embeddings ({type(exc).__name__})") from exc
                if r.status_code != 200:
                    raise EmbeddingError(f"Ollama embedding failed ({r.status_code}); is '{self.model}' pulled?")
                data = r.json().get("embeddings") or []
                if len(data) != len(batch):
                    raise EmbeddingError("Ollama returned the wrong number of embeddings")
                vectors.extend(_normalise([float(x) for x in v]) for v in data)
        return vectors


class SentenceTransformerEmbedder:
    """Runs in-process (CPU). The model is downloaded once from Hugging Face, then cached."""

    _cache: dict[str, object] = {}
    _lock = threading.Lock()

    def __init__(self, model: str) -> None:
        self.model = model
        self.identifier = f"sentence_transformers:{model}"

    def _model(self):  # type: ignore[no-untyped-def]
        with self._lock:
            if self.model not in self._cache:
                try:
                    from sentence_transformers import SentenceTransformer
                except ImportError as exc:
                    raise EmbeddingError("sentence-transformers is not installed") from exc
                self._cache[self.model] = SentenceTransformer(self.model, device="cpu")
            return self._cache[self.model]

    def embed(self, texts: list[str]) -> list[list[float]]:
        vectors = self._model().encode(texts, batch_size=32, normalize_embeddings=True,  # type: ignore[attr-defined]
                                       show_progress_bar=False)
        return [list(map(float, v)) for v in vectors]


class HashEmbedder:
    """Deterministic bag-of-words embedding (feature hashing). For tests and offline demos only:
    it matches shared words, not meaning."""

    def __init__(self, dims: int = 512) -> None:
        self.dims = dims
        self.identifier = f"hash:{dims}"

    def embed(self, texts: list[str]) -> list[list[float]]:
        out = []
        for text in texts:
            vector = [0.0] * self.dims
            for token in re.findall(r"[a-z0-9]{2,}", text.lower()):
                h = int.from_bytes(hashlib.blake2b(token.encode(), digest_size=8).digest(), "big")
                vector[h % self.dims] += 1.0 if (h >> 63) & 1 else -1.0
            out.append(_normalise(vector))
        return out


def build_embedder(provider: str, model: str, *, ollama_base_url: str) -> Embedder:
    if provider == "ollama":
        return OllamaEmbedder(ollama_base_url, model)
    if provider == "sentence_transformers":
        return SentenceTransformerEmbedder(model)
    if provider == "hash":
        return HashEmbedder()
    raise EmbeddingError(f"Unknown embedding provider: {provider}")


__all__ = ["Embedder", "EmbeddingError", "HashEmbedder", "OllamaEmbedder", "SentenceTransformerEmbedder",
           "build_embedder"]

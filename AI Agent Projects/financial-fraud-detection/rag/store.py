"""ChromaDB vector store wrapper.

Access control lives in chunk metadata so Chroma filters *before* ranking: each chunk carries
``role_<ROLE>: true`` for every role allowed to read it, plus ``approved`` and ``is_current``.
Search always adds these filters; the service re-checks every hit against the database too.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROLE_PREFIX = "role_"


@dataclass(frozen=True)
class StoredHit:
    chunk_id: str
    text: str
    metadata: dict[str, Any]
    similarity: float  # cosine similarity, 1 = identical


def role_flags(roles: list[str]) -> dict[str, bool]:
    return {f"{ROLE_PREFIX}{r}": True for r in roles}


def collection_name(embedder_identifier: str) -> str:
    """One collection per embedding model: vectors from different models never mix."""
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", embedder_identifier).strip("-").lower()
    return f"knowledge-{slug}"[:60]


class VectorStore:
    def __init__(self, path: Path, embedder_identifier: str, *, exact_search_max: int = 20_000) -> None:
        import chromadb
        from chromadb.config import Settings as ChromaSettings

        path.mkdir(parents=True, exist_ok=True)
        self._client = chromadb.PersistentClient(path=str(path), settings=ChromaSettings(anonymized_telemetry=False,
                                                                                        allow_reset=False))
        self.embedder_identifier = embedder_identifier
        self.exact_search_max = exact_search_max  # readable chunks ranked exactly up to this many
        self._collection = self._client.get_or_create_collection(
            collection_name(embedder_identifier),
            metadata={"hnsw:space": "cosine", "embedder": embedder_identifier},
        )
        self._lock = threading.Lock()

    @property
    def name(self) -> str:
        return self._collection.name

    def count(self) -> int:
        return self._collection.count()

    def upsert(self, ids: list[str], vectors: list[list[float]], texts: list[str],
               metadatas: list[dict[str, Any]]) -> None:
        with self._lock:
            for start in range(0, len(ids), 500):
                end = start + 500
                self._collection.upsert(ids=ids[start:end], embeddings=vectors[start:end], documents=texts[start:end],
                                        metadatas=metadatas[start:end])

    def delete_where(self, where: dict[str, Any]) -> None:
        with self._lock:
            self._collection.delete(where=where)

    def update_metadata_where(self, where: dict[str, Any], changes: dict[str, Any],
                              drop_prefix: str | None = None) -> int:
        """Merge ``changes`` into the metadata of every matching chunk (optionally removing keys
        that start with ``drop_prefix`` first, e.g. to replace role flags)."""
        with self._lock:
            found = self._collection.get(where=where, include=["metadatas"])
            ids = found["ids"]
            if not ids:
                return 0
            metas = []
            for meta in found["metadatas"] or []:
                base = {k: v for k, v in (meta or {}).items() if not (drop_prefix and k.startswith(drop_prefix))}
                metas.append({**base, **changes})
            for start in range(0, len(ids), 500):
                self._collection.update(ids=ids[start:start + 500], metadatas=metas[start:start + 500])
            return len(ids)

    def get_chunks(self, where: dict[str, Any], limit: int = 200) -> list[StoredHit]:
        found = self._collection.get(where=where, include=["documents", "metadatas"], limit=limit)
        return [StoredHit(i, d or "", m or {}, 1.0)
                for i, d, m in zip(found["ids"], found["documents"] or [], found["metadatas"] or [], strict=False)]

    def query(self, vector: list[float], *, roles: list[str], categories: list[str] | None, n: int) -> list[StoredHit]:
        if not roles:
            return []
        clauses: list[dict[str, Any]] = [{"approved": True}, {"is_current": True}]
        role_clauses = [{f"{ROLE_PREFIX}{r}": True} for r in roles]
        clauses.append(role_clauses[0] if len(role_clauses) == 1 else {"$or": role_clauses})
        if categories:
            clauses.append({"category": {"$in": list(categories)}})
        where = {"$and": clauses}
        # Filtered HNSW search can miss everything when most nearby vectors fail the filter (seen with
        # one large unapproved draft: 0 hits although the approved chunk existed). When the readable set
        # is small enough, rank it exactly instead; use the approximate index only above that size.
        with self._lock:
            allowed = self._collection.get(where=where, include=[])["ids"]
        if not allowed:
            return []
        if len(allowed) <= self.exact_search_max:
            return self._exact(vector, where, n)
        result = self._collection.query(query_embeddings=[vector], n_results=max(1, n), where=where,
                                        include=["documents", "metadatas", "distances"])
        hits = []
        for i, d, m, dist in zip(result["ids"][0], result["documents"][0], result["metadatas"][0],
                                 result["distances"][0], strict=False):
            hits.append(StoredHit(i, d or "", m or {}, max(0.0, 1.0 - float(dist))))
        return hits

    def _exact(self, vector: list[float], where: dict[str, Any], n: int) -> list[StoredHit]:
        import numpy as np

        with self._lock:
            found = self._collection.get(where=where, include=["embeddings", "documents", "metadatas"])
        matrix = np.asarray(found["embeddings"], dtype=np.float32)
        q = np.asarray(vector, dtype=np.float32)
        norms = np.linalg.norm(matrix, axis=1) * (np.linalg.norm(q) or 1.0)
        sims = matrix @ q / np.where(norms == 0, 1.0, norms)  # cosine, like the collection's metric
        order = np.argsort(-sims)[:max(1, n)]
        return [StoredHit(found["ids"][i], (found["documents"][i] or ""), found["metadatas"][i] or {},
                          max(0.0, float(sims[i]))) for i in order]

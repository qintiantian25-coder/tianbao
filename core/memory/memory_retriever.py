"""Safe semantic retrieval over the Qdrant memory index.

Qdrant is only a candidate generator.  Every hit is re-read from SQLite with
the authenticated owner_id and re-checked for status/scope/authorization before
the memory content is returned.

The default daily-dialogue policy only accepts ``active`` memories.  Archived,
deleted, candidate-only, and other-owner memories are dropped even when a
stale/wrong vector is returned by the index.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Protocol, Sequence, runtime_checkable

from .embedding_service import EmbeddingService
from .memory_store import (
    ALLOWED_SCOPES,
    ALLOWED_STATUSES,
    MemoryNotFoundError,
    MemoryStore,
)
from .memory_types import check_owner_id

DEFAULT_ALLOWED_STATUSES = ("active",)
DEFAULT_ALLOWED_SCOPES = ("private", "shared")
MAX_TOP_K = 50
MAX_QUERY_CHARS = 2000


@runtime_checkable
class VectorMemoryIndex(Protocol):
    def search(
        self,
        query_vector: Sequence[float],
        *,
        owner_id: str,
        allowed_statuses: Sequence[str],
        allowed_scopes: Sequence[str],
        limit: int,
        score_threshold: Optional[float] = None,
    ) -> list[dict[str, Any]]:
        ...


@dataclass(frozen=True)
class MemorySearchResult:
    memory: dict[str, Any]
    score: float
    source: str = "qdrant"
    indexed_content_version: Optional[int] = None
    stale_index: bool = False

    @property
    def memory_id(self) -> int:
        return int(self.memory["memory_id"])

    def as_dict(self) -> dict[str, Any]:
        memory = self.memory
        return {
            "memory_id": memory["memory_id"],
            "owner_id": memory["owner_id"],
            "content": memory["content"],
            "type": memory["type"],
            "scope": memory["scope"],
            "status": memory["status"],
            "importance": memory["importance"],
            "confirmed_core": memory["confirmed_core"],
            "content_version": memory["content_version"],
            "created_at": memory["created_at"],
            "updated_at": memory["updated_at"],
            "score": round(float(self.score), 8),
            "source": self.source,
            "indexed_content_version": self.indexed_content_version,
            "stale_index": self.stale_index,
            "explanation": {
                "semantic_score": round(float(self.score), 8),
                "sqlite_owner_verified": True,
                "sqlite_status_verified": True,
                "sqlite_scope_verified": True,
                "stale_index": self.stale_index,
            },
        }


def _validate_config_values(
    values: Sequence[str],
    allowed: frozenset[str],
    name: str,
) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)):
        raise TypeError(f"{name} must be a sequence of strings")
    cleaned = tuple(dict.fromkeys(str(value) for value in values))
    if not cleaned:
        raise ValueError(f"{name} must not be empty")
    unknown = [value for value in cleaned if value not in allowed]
    if unknown:
        raise ValueError(f"unknown {name}: {', '.join(unknown)}")
    return cleaned


class MemoryRetriever:
    """Embed a Chinese query, search Qdrant, then authoritively verify SQLite."""

    def __init__(
        self,
        store: MemoryStore,
        embedding_service: EmbeddingService,
        vector_index: VectorMemoryIndex,
        *,
        allowed_statuses: Sequence[str] = DEFAULT_ALLOWED_STATUSES,
        allowed_scopes: Sequence[str] = DEFAULT_ALLOWED_SCOPES,
        candidate_multiplier: int = 4,
        max_candidates: int = 200,
        score_threshold: Optional[float] = None,
        max_query_chars: int = MAX_QUERY_CHARS,
        source_name: str = "qdrant",
    ) -> None:
        if not isinstance(store, MemoryStore):
            raise TypeError("store must be a MemoryStore")
        if vector_index is None or not callable(
            getattr(vector_index, "search", None)
        ):
            raise TypeError("vector_index must implement search(...)")
        if type(candidate_multiplier) is not int or candidate_multiplier < 1:
            raise ValueError("candidate_multiplier must be a positive integer")
        if type(max_candidates) is not int or max_candidates < 1:
            raise ValueError("max_candidates must be a positive integer")
        if type(max_query_chars) is not int or max_query_chars < 1:
            raise ValueError("max_query_chars must be a positive integer")
        if score_threshold is not None:
            score_threshold = float(score_threshold)
            if not math.isfinite(score_threshold):
                raise ValueError("score_threshold must be finite")
        if not isinstance(source_name, str) or not source_name.strip():
            raise ValueError("source_name must be a non-empty string")

        self.store = store
        self.embedding_service = embedding_service
        self.vector_index = vector_index
        self.allowed_statuses = _validate_config_values(
            allowed_statuses, ALLOWED_STATUSES, "allowed_statuses"
        )
        self.allowed_scopes = _validate_config_values(
            allowed_scopes, ALLOWED_SCOPES, "allowed_scopes"
        )
        self.candidate_multiplier = candidate_multiplier
        self.max_candidates = max_candidates
        self.score_threshold = score_threshold
        self.max_query_chars = max_query_chars
        self.source_name = source_name.strip()

    def search_memories(
        self,
        query: str,
        owner_id: str,
        *,
        top_k: int = 5,
    ) -> list[MemorySearchResult]:
        """Return top-k SQLite-verified memories for one authenticated owner."""

        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be a non-empty string")
        query = query.strip()
        if len(query) > self.max_query_chars:
            raise ValueError(
                f"query must be at most {self.max_query_chars} characters"
            )
        if not check_owner_id(owner_id):
            raise ValueError("owner_id must be a non-empty authenticated string")
        if type(top_k) is not int or not 1 <= top_k <= MAX_TOP_K:
            raise ValueError(f"top_k must be an integer in [1, {MAX_TOP_K}]")

        candidate_limit = min(
            max(top_k * self.candidate_multiplier, top_k),
            self.max_candidates,
        )
        query_vector = self.embedding_service.embed_query(query)
        if not query_vector:
            raise RuntimeError("embedding service returned an empty query vector")

        hits = self.vector_index.search(
            query_vector,
            owner_id=owner_id,
            allowed_statuses=self.allowed_statuses,
            allowed_scopes=self.allowed_scopes,
            limit=candidate_limit,
            score_threshold=self.score_threshold,
        )
        if hits is None:
            return []

        results_by_id: dict[int, MemorySearchResult] = {}

        for hit in hits:
            if not isinstance(hit, Mapping):
                continue
            try:
                memory_id = int(hit["memory_id"])
                score = float(hit["score"])
            except (KeyError, TypeError, ValueError):
                continue
            if memory_id <= 0 or not math.isfinite(score):
                continue
            payload = hit.get("payload") or {}
            if not isinstance(payload, Mapping):
                payload = {}

            payload_owner = payload.get("owner_id")
            if payload_owner is not None and payload_owner != owner_id:
                # A stale/corrupt vector must never cross an owner boundary.
                continue

            try:
                memory = self.store.get_memory(memory_id, owner_id)
            except MemoryNotFoundError:
                # Deleted, other-owner, or otherwise not visible: fail closed.
                continue

            if memory.get("owner_id") != owner_id:
                continue
            if memory.get("status") not in self.allowed_statuses:
                continue
            if memory.get("scope") not in self.allowed_scopes:
                continue

            indexed_version: Optional[int]
            raw_indexed = payload.get("content_version")
            try:
                indexed_version = int(raw_indexed)
            except (TypeError, ValueError):
                indexed_version = None
            stale_index = (
                indexed_version is not None
                and indexed_version != int(memory["content_version"])
            )

            candidate = MemorySearchResult(
                memory=memory,
                score=score,
                source=self.source_name,
                indexed_content_version=indexed_version,
                stale_index=stale_index,
            )
            existing = results_by_id.get(memory_id)
            if existing is None or candidate.score > existing.score:
                results_by_id[memory_id] = candidate

        results = list(results_by_id.values())
        results.sort(key=lambda item: (-item.score, item.memory_id))
        return results[:top_k]


def search_memories(
    store: MemoryStore,
    embedding_service: EmbeddingService,
    vector_index: VectorMemoryIndex,
    query: str,
    owner_id: str,
    *,
    top_k: int = 5,
    **retriever_options: Any,
) -> list[dict[str, Any]]:
    """Convenience wrapper returning serializable result dictionaries."""

    retriever = MemoryRetriever(
        store,
        embedding_service,
        vector_index,
        **retriever_options,
    )
    return [
        result.as_dict()
        for result in retriever.search_memories(
            query, owner_id, top_k=top_k
        )
    ]


__all__ = [
    "DEFAULT_ALLOWED_SCOPES",
    "DEFAULT_ALLOWED_STATUSES",
    "MAX_QUERY_CHARS",
    "MAX_TOP_K",
    "MemoryRetriever",
    "MemorySearchResult",
    "VectorMemoryIndex",
    "search_memories",
]

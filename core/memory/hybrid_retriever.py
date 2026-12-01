"""Basic deterministic Hybrid RAG for TianBao memory.

Semantic candidates come from Qdrant (via MemoryRetriever); keyword candidates
come from an in-memory SQLite FTS5 trigram index built from the authoritative
SQLite rows.  Results are fused with Reciprocal Rank Fusion (RRF), which is
stable and avoids comparing uncalibrated cosine/BM25 magnitudes.

FTS5 trigram limitation: CJK queries shorter than three characters cannot be
matched by the trigram tokenizer.  Those queries still use semantic retrieval.
"""

from __future__ import annotations

import math
import re
import sqlite3
from dataclasses import dataclass
from typing import Any, Optional, Sequence

from .embedding_service import EmbeddingService
from .memory_retriever import (
    DEFAULT_ALLOWED_SCOPES,
    DEFAULT_ALLOWED_STATUSES,
    MAX_QUERY_CHARS,
    MAX_TOP_K,
    MemoryRetriever,
    VectorMemoryIndex,
)
from .memory_store import (
    ALLOWED_SCOPES,
    ALLOWED_STATUSES,
    MemoryNotFoundError,
    MemoryStore,
)
from .memory_types import check_owner_id

_CJK_RE = re.compile(r"[㐀-鿿]+")
_WORD_RE = re.compile(r"[A-Za-z0-9_]{3,}")


@dataclass(frozen=True)
class KeywordSearchHit:
    memory: dict[str, Any]
    bm25: float
    rank: int


@dataclass(frozen=True)
class HybridSearchResult:
    memory: dict[str, Any]
    score: float
    sources: tuple[str, ...]
    semantic_score: Optional[float] = None
    keyword_bm25: Optional[float] = None
    semantic_rank: Optional[int] = None
    keyword_rank: Optional[int] = None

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
            "content_version": memory["content_version"],
            "score": round(float(self.score), 8),
            "sources": list(self.sources),
            "semantic_score": (
                round(float(self.semantic_score), 8)
                if self.semantic_score is not None
                else None
            ),
            "keyword_bm25": self.keyword_bm25,
            "semantic_rank": self.semantic_rank,
            "keyword_rank": self.keyword_rank,
            "explanation": {
                "fusion": "rrf",
                "sources": list(self.sources),
                "sqlite_owner_verified": True,
                "sqlite_status_verified": True,
            },
        }


def _escape_fts_query_token(token: str) -> str:
    return '"' + token.replace('"', '""') + '"'


def _fts_terms(query: str) -> list[str]:
    """Generate deterministic CJK trigrams and Latin terms for FTS5."""

    terms: list[str] = []
    seen: set[str] = set()
    for segment in _CJK_RE.findall(query):
        if len(segment) >= 3:
            pieces = [segment[index:index + 3] for index in range(len(segment) - 2)]
        else:
            # Trigram cannot match a <3-char CJK token.  Keep it for a LIKE
            # fallback only; do not put it into the MATCH expression.
            pieces = []
        for piece in pieces:
            if piece not in seen:
                seen.add(piece)
                terms.append(piece)
    for word in _WORD_RE.findall(query):
        if word not in seen:
            seen.add(word)
            terms.append(word)
    return terms


class KeywordMemoryIndex:
    """Ephemeral FTS5 index built from current SQLite rows for one owner."""

    def __init__(
        self,
        store: MemoryStore,
        *,
        allowed_statuses: Sequence[str] = DEFAULT_ALLOWED_STATUSES,
        allowed_scopes: Sequence[str] = DEFAULT_ALLOWED_SCOPES,
        max_memories: int = 2000,
    ) -> None:
        if not isinstance(store, MemoryStore):
            raise TypeError("store must be a MemoryStore")
        if type(max_memories) is not int or max_memories < 1:
            raise ValueError("max_memories must be positive")
        self.store = store
        self.allowed_statuses = tuple(allowed_statuses)
        self.allowed_scopes = tuple(allowed_scopes)
        self.max_memories = max_memories
        unknown_statuses = set(self.allowed_statuses) - ALLOWED_STATUSES
        unknown_scopes = set(self.allowed_scopes) - ALLOWED_SCOPES
        if not self.allowed_statuses or unknown_statuses:
            raise ValueError("invalid allowed_statuses")
        if not self.allowed_scopes or unknown_scopes:
            raise ValueError("invalid allowed_scopes")

    def _load_memories(self, owner_id: str) -> list[dict[str, Any]]:
        memories: list[dict[str, Any]] = []
        seen: set[int] = set()
        for status in self.allowed_statuses:
            for scope in self.allowed_scopes:
                offset = 0
                while len(memories) < self.max_memories:
                    page = self.store.list_memories(
                        owner_id,
                        status=status,
                        scope=scope,
                        limit=500,
                        offset=offset,
                    )
                    for memory in page:
                        memory_id = int(memory["memory_id"])
                        if memory_id in seen:
                            continue
                        seen.add(memory_id)
                        memories.append(memory)
                        if len(memories) >= self.max_memories:
                            break
                    if len(page) < 500:
                        break
                    offset += len(page)
        return memories

    def search(
        self,
        query: str,
        owner_id: str,
        *,
        limit: int = 10,
    ) -> list[KeywordSearchHit]:
        if not isinstance(query, str) or not query.strip():
            return []
        if not check_owner_id(owner_id):
            raise ValueError("owner_id must be non-empty")
        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be a positive integer")

        terms = _fts_terms(query.strip())
        if not terms:
            return []
        fts_expression = " OR ".join(_escape_fts_query_token(term) for term in terms)
        memories = self._load_memories(owner_id)
        if not memories:
            return []

        conn = sqlite3.connect(":memory:")
        try:
            try:
                conn.execute(
                    "CREATE VIRTUAL TABLE memory_fts "
                    "USING fts5(content, tokenize='trigram')"
                )
            except sqlite3.OperationalError:
                return []
            by_id: dict[int, dict[str, Any]] = {}
            for memory in memories:
                memory_id = int(memory["memory_id"])
                by_id[memory_id] = memory
                conn.execute(
                    "INSERT INTO memory_fts(rowid, content) VALUES (?, ?)",
                    (memory_id, memory["content"]),
                )
            try:
                rows = conn.execute(
                    """
                    SELECT rowid, bm25(memory_fts) AS bm25_score
                    FROM memory_fts
                    WHERE memory_fts MATCH ?
                    ORDER BY bm25_score, rowid
                    LIMIT ?
                    """,
                    (fts_expression, limit),
                ).fetchall()
            except sqlite3.OperationalError:
                return []
        finally:
            conn.close()

        hits: list[KeywordSearchHit] = []
        for rank, (memory_id, bm25_score) in enumerate(rows, start=1):
            memory = by_id.get(int(memory_id))
            if memory is None:
                continue
            if memory.get("status") not in self.allowed_statuses:
                continue
            if memory.get("scope") not in self.allowed_scopes:
                continue
            hits.append(
                KeywordSearchHit(
                    memory=memory,
                    bm25=float(bm25_score),
                    rank=rank,
                )
            )
        return hits


class HybridMemoryRetriever:
    """RRF fusion of SQLite FTS5 keyword hits and Qdrant semantic hits."""

    def __init__(
        self,
        store: MemoryStore,
        embedding_service: EmbeddingService,
        vector_index: VectorMemoryIndex,
        *,
        allowed_statuses: Sequence[str] = DEFAULT_ALLOWED_STATUSES,
        allowed_scopes: Sequence[str] = DEFAULT_ALLOWED_SCOPES,
        semantic_top_k: int = 10,
        keyword_top_k: int = 10,
        rrf_k: int = 60,
        semantic_weight: float = 1.0,
        keyword_weight: float = 0.7,
        max_memories: int = 2000,
        score_threshold: Optional[float] = None,
    ) -> None:
        if type(semantic_top_k) is not int or semantic_top_k < 1:
            raise ValueError("semantic_top_k must be positive")
        if type(keyword_top_k) is not int or keyword_top_k < 1:
            raise ValueError("keyword_top_k must be positive")
        if type(rrf_k) is not int or rrf_k < 1:
            raise ValueError("rrf_k must be positive")
        if not math.isfinite(semantic_weight) or semantic_weight < 0:
            raise ValueError("semantic_weight must be finite and non-negative")
        if not math.isfinite(keyword_weight) or keyword_weight < 0:
            raise ValueError("keyword_weight must be finite and non-negative")
        if semantic_weight == 0 and keyword_weight == 0:
            raise ValueError("at least one fusion weight must be positive")

        self.store = store
        self.semantic = MemoryRetriever(
            store,
            embedding_service,
            vector_index,
            allowed_statuses=allowed_statuses,
            allowed_scopes=allowed_scopes,
            score_threshold=score_threshold,
        )
        self.keyword_index = KeywordMemoryIndex(
            store,
            allowed_statuses=allowed_statuses,
            allowed_scopes=allowed_scopes,
            max_memories=max_memories,
        )
        self.allowed_statuses = tuple(self.semantic.allowed_statuses)
        self.allowed_scopes = tuple(self.semantic.allowed_scopes)
        self.semantic_top_k = semantic_top_k
        self.keyword_top_k = keyword_top_k
        self.rrf_k = rrf_k
        self.semantic_weight = float(semantic_weight)
        self.keyword_weight = float(keyword_weight)

    def search_memories(
        self,
        query: str,
        owner_id: str,
        *,
        top_k: int = 5,
    ) -> list[HybridSearchResult]:
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be a non-empty string")
        query = query.strip()
        if len(query) > MAX_QUERY_CHARS:
            raise ValueError(f"query must be at most {MAX_QUERY_CHARS} characters")
        if not check_owner_id(owner_id):
            raise ValueError("owner_id must be a non-empty authenticated string")
        if type(top_k) is not int or not 1 <= top_k <= MAX_TOP_K:
            raise ValueError(f"top_k must be an integer in [1, {MAX_TOP_K}]")

        semantic_results = self.semantic.search_memories(
            query,
            owner_id,
            top_k=self.semantic_top_k,
        )
        keyword_results = self.keyword_index.search(
            query,
            owner_id,
            limit=self.keyword_top_k,
        )

        fused: dict[int, dict[str, Any]] = {}

        def add_candidate(
            memory: dict[str, Any],
            *,
            semantic_score: Optional[float] = None,
            keyword_bm25: Optional[float] = None,
            semantic_rank: Optional[int] = None,
            keyword_rank: Optional[int] = None,
        ) -> None:
            memory_id = int(memory["memory_id"])
            current = fused.get(memory_id)
            if current is None:
                current = {
                    "memory": memory,
                    "score": 0.0,
                    "sources": [],
                    "semantic_score": None,
                    "keyword_bm25": None,
                    "semantic_rank": None,
                    "keyword_rank": None,
                }
                fused[memory_id] = current
            if semantic_rank is not None:
                current["score"] += self.semantic_weight / (
                    self.rrf_k + semantic_rank
                )
                current["semantic_score"] = semantic_score
                current["semantic_rank"] = semantic_rank
                if "semantic" not in current["sources"]:
                    current["sources"].append("semantic")
            if keyword_rank is not None:
                current["score"] += self.keyword_weight / (
                    self.rrf_k + keyword_rank
                )
                current["keyword_bm25"] = keyword_bm25
                current["keyword_rank"] = keyword_rank
                if "keyword" not in current["sources"]:
                    current["sources"].append("keyword")

        for rank, result in enumerate(semantic_results, start=1):
            add_candidate(
                result.memory,
                semantic_score=result.score,
                semantic_rank=rank,
            )
        for hit in keyword_results:
            # Re-read authoritative SQLite state; keyword index was built from
            # SQLite, but a concurrent mutation could have occurred.
            try:
                memory = self.store.get_memory(
                    hit.memory["memory_id"], owner_id
                )
            except MemoryNotFoundError:
                continue
            if memory.get("status") not in self.allowed_statuses:
                continue
            if memory.get("scope") not in self.allowed_scopes:
                continue
            add_candidate(
                memory,
                keyword_bm25=hit.bm25,
                keyword_rank=hit.rank,
            )

        # Final fail-closed revalidation for every fused candidate.  This
        # closes the window between semantic retrieval, keyword retrieval and
        # an archive/delete/status change in SQLite.
        results: list[HybridSearchResult] = []
        for value in fused.values():
            try:
                memory = self.store.get_memory(
                    value["memory"]["memory_id"], owner_id
                )
            except MemoryNotFoundError:
                continue
            if memory.get("status") not in self.allowed_statuses:
                continue
            if memory.get("scope") not in self.allowed_scopes:
                continue
            results.append(
                HybridSearchResult(
                    memory=memory,
                    score=value["score"],
                    sources=tuple(value["sources"]),
                    semantic_score=value["semantic_score"],
                    keyword_bm25=value["keyword_bm25"],
                    semantic_rank=value["semantic_rank"],
                    keyword_rank=value["keyword_rank"],
                )
            )
        results.sort(key=lambda item: (-item.score, item.memory_id))
        return results[:top_k]


__all__ = [
    "HybridMemoryRetriever",
    "HybridSearchResult",
    "KeywordMemoryIndex",
    "KeywordSearchHit",
]

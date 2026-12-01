"""Deterministic test doubles for vector-memory tests (not production)."""

from __future__ import annotations

import hashlib
import math
from typing import Any, Mapping, Optional, Sequence

DIMENSION = 16


def _normalize(values: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(value * value for value in values))
    if norm == 0:
        return [0.0] * len(values)
    return [float(value) / norm for value in values]


def _group_vectors() -> list[tuple[tuple[str, ...], list[float]]]:
    raw = [
        (("草莓", "蛋糕", "甜点", "巧克力", "dessert"), [1.0, 0.0, 0.0, 0.0] + [0.0] * 12),
        (("牛奶", "饮料", "热饮"), [0.0, 1.0, 0.0, 0.0] + [0.0] * 12),
        (("机器人", "维修", "修好"), [0.0, 0.0, 1.0, 0.0] + [0.0] * 12),
        (("天气", "晴天", "下雨"), [0.0, 0.0, 0.0, 1.0] + [0.0] * 12),
    ]
    return [(keywords, _normalize(vector)) for keywords, vector in raw]


_GROUPS = _group_vectors()


class KeywordEmbeddingService:
    """Tiny deterministic semantic stand-in used only in tests.

    It intentionally maps cake/dessert phrases to the same direction and
    milk/robot/weather phrases to different directions.  It is not a model and
    must not be used as evidence of real semantic quality.
    """

    dimension = DIMENSION

    def __init__(self) -> None:
        self.document_calls: list[list[str]] = []
        self.query_calls: list[str] = []
        self.info_calls = 0

    def _vector(self, text: str) -> list[float]:
        for keywords, vector in _GROUPS:
            if any(keyword in text for keyword in keywords):
                return list(vector)
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        values = [((digest[index] / 255.0) * 2.0) - 1.0 for index in range(DIMENSION)]
        return _normalize(values)

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        batch = [str(text) for text in texts]
        self.document_calls.append(batch)
        return [self._vector(text) for text in batch]

    def embed_query(self, text: str) -> list[float]:
        text = str(text)
        self.query_calls.append(text)
        return self._vector(text)

    def info(self) -> dict[str, Any]:
        self.info_calls += 1
        return {
            "model_name": "test-keyword-embedding",
            "dimension": DIMENSION,
            "device": "cpu",
            "normalize": True,
        }


class FakeVectorIndex:
    """Records search arguments and returns configured hits."""

    def __init__(self, hits: Optional[list[Mapping[str, Any]]] = None) -> None:
        self.hits = list(hits or [])
        self.calls: list[dict[str, Any]] = []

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
        self.calls.append(
            {
                "query_vector": list(query_vector),
                "owner_id": owner_id,
                "allowed_statuses": tuple(allowed_statuses),
                "allowed_scopes": tuple(allowed_scopes),
                "limit": limit,
                "score_threshold": score_threshold,
            }
        )
        return [dict(hit) for hit in self.hits[:limit]]

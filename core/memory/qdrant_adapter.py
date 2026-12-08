"""Qdrant vector-index adapter for TianBao long-term memories.

SQLite remains authoritative.  Qdrant stores only semantic vectors and
filterable metadata; memory content is never duplicated into the payload.
The adapter supports:

* Qdrant Local mode (``QdrantClient(path=...)``) when Docker/server Qdrant is
  unavailable.
* Remote Qdrant via HTTP.

``qdrant-client`` is imported lazily so the core SQLite/outbox tests do not
require vector dependencies.
"""

from __future__ import annotations

import os
import threading
from collections import OrderedDict
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from .embedding_service import EmbeddingService
from .vector_outbox import (
    PermanentSyncError,
    RetryableSyncError,
    VectorPointMissingError,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_COLLECTION_NAME = "tianbao_memories"
DEFAULT_LOCAL_PATH = PROJECT_ROOT / "data" / "memory" / "qdrant_local"
DEFAULT_EMBEDDING_CACHE_SIZE = 512


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _validate_memory(memory: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(memory, Mapping):
        raise TypeError("memory must be a mapping")
    try:
        memory_id = int(memory["memory_id"])
        content_version = int(memory["content_version"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("memory must contain integer memory_id/content_version") from exc
    if memory_id <= 0:
        raise ValueError("memory_id must be positive")
    if content_version < 1:
        raise ValueError("content_version must be positive")
    owner_id = memory.get("owner_id")
    if not isinstance(owner_id, str) or not owner_id.strip():
        raise ValueError("memory must have a non-empty owner_id")
    content = memory.get("content")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("memory must have non-empty content")
    return dict(memory)


def _translate_qdrant_error(exc: BaseException, action: str) -> None:
    """Convert client failures to Outbox-retryable/permanent exceptions.

    Exception messages are not copied because they may include request bodies
    or implementation details.  Only the class name/HTTP status is retained.
    """

    status = getattr(exc, "status_code", None)
    name = type(exc).__name__
    if status is not None:
        try:
            status_int = int(status)
        except (TypeError, ValueError):
            status_int = None
        if status_int is not None:
            if status_int == 404:
                raise VectorPointMissingError(
                    f"{action}: HTTP 404"
                ) from exc
            if status_int == 429 or status_int >= 500:
                raise RetryableSyncError(
                    f"{action}: HTTP {status_int}"
                ) from exc
            if 400 <= status_int < 500:
                raise PermanentSyncError(
                    f"{action}: HTTP {status_int}"
                ) from exc

    retryable_names = {
        "ConnectError",
        "ConnectionError",
        "ReadTimeout",
        "TimeoutException",
        "ResponseHandlingException",
        "TransportError",
        "RemoteProtocolError",
    }
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        raise RetryableSyncError(f"{action}: {name}") from exc
    if name in retryable_names:
        raise RetryableSyncError(f"{action}: {name}") from exc

    # Unknown client failures are retried rather than silently losing a
    # memory.  The Outbox records only the exception class name.
    raise RetryableSyncError(f"{action}: {name}") from exc


class QdrantVectorIndexAdapter:
    """Idempotent Qdrant implementation of VectorIndexAdapter."""

    def __init__(
        self,
        client: Any,
        embedding_service: EmbeddingService,
        collection_name: str = DEFAULT_COLLECTION_NAME,
        *,
        vector_size: Optional[int] = None,
        ensure_collection: bool = True,
        create_payload_indexes: bool = True,
        client_lock: Optional[threading.RLock] = None,
        owns_client: bool = False,
        embedding_cache_size: int = DEFAULT_EMBEDDING_CACHE_SIZE,
    ) -> None:
        if not isinstance(collection_name, str) or not collection_name.strip():
            raise ValueError("collection_name must be a non-empty string")
        if type(embedding_cache_size) is not int or embedding_cache_size < 1:
            raise ValueError("embedding_cache_size must be positive")

        self.client = client
        self.embedding_service = embedding_service
        self.collection_name = collection_name.strip()
        self.vector_size = int(vector_size or embedding_service.dimension)
        if self.vector_size < 1:
            raise ValueError("vector_size must be positive")
        self.create_payload_indexes = bool(create_payload_indexes)
        self._client_lock = client_lock
        self._owns_client = bool(owns_client)
        self._embedding_cache_size = embedding_cache_size
        self._embedding_cache: OrderedDict[tuple[int, int], list[float]] = (
            OrderedDict()
        )
        self._cache_lock = threading.RLock()

        if ensure_collection:
            self.ensure_collection()

    # ------------------------------------------------------------------
    # Construction helpers
    # ------------------------------------------------------------------
    @classmethod
    def from_local(
        cls,
        path: Any,
        embedding_service: EmbeddingService,
        collection_name: str = DEFAULT_COLLECTION_NAME,
        **options: Any,
    ) -> "QdrantVectorIndexAdapter":
        from qdrant_client import QdrantClient

        local_path = Path(path).expanduser().resolve()
        local_path.mkdir(parents=True, exist_ok=True)
        client = QdrantClient(path=str(local_path))
        # Qdrant Local uses process-local mutable storage; serialise client
        # calls for safety while still allowing SQLite/outbox concurrency.
        return cls(
            client,
            embedding_service,
            collection_name,
            client_lock=threading.RLock(),
            owns_client=True,
            create_payload_indexes=False,
            **options,
        )

    @classmethod
    def from_url(
        cls,
        url: str,
        embedding_service: EmbeddingService,
        collection_name: str = DEFAULT_COLLECTION_NAME,
        *,
        api_key: Optional[str] = None,
        timeout: float = 10.0,
        prefer_grpc: bool = False,
        **options: Any,
    ) -> "QdrantVectorIndexAdapter":
        from qdrant_client import QdrantClient

        if not isinstance(url, str) or not url.strip():
            raise ValueError("url must be a non-empty string")
        client = QdrantClient(
            url=url.strip(),
            api_key=api_key or None,
            timeout=timeout,
            prefer_grpc=bool(prefer_grpc),
        )
        return cls(
            client,
            embedding_service,
            collection_name,
            owns_client=True,
            **options,
        )

    @classmethod
    def from_env(
        cls,
        embedding_service: EmbeddingService,
        **overrides: Any,
    ) -> "QdrantVectorIndexAdapter":
        collection = overrides.pop(
            "collection_name",
            os.environ.get("TIANBAO_QDRANT_COLLECTION", DEFAULT_COLLECTION_NAME),
        )
        local_path = os.environ.get("TIANBAO_QDRANT_LOCAL_PATH")
        url = os.environ.get("TIANBAO_QDRANT_URL")
        mode = os.environ.get("TIANBAO_QDRANT_MODE", "auto").strip().lower()
        if mode not in {"auto", "local", "http"}:
            raise ValueError("TIANBAO_QDRANT_MODE must be auto, local or http")

        use_http = mode == "http" or (
            mode == "auto" and bool(url)
        )
        if use_http:
            if not url:
                raise ValueError("TIANBAO_QDRANT_URL is required for http mode")
            return cls.from_url(
                url,
                embedding_service,
                collection,
                api_key=os.environ.get("TIANBAO_QDRANT_API_KEY"),
                **overrides,
            )
        return cls.from_local(
            local_path or DEFAULT_LOCAL_PATH,
            embedding_service,
            collection,
            **overrides,
        )

    # ------------------------------------------------------------------
    # Collection/storage helpers
    # ------------------------------------------------------------------
    @contextmanager
    def _client_scope(self):
        if self._client_lock is None:
            with nullcontext():
                yield
            return
        with self._client_lock:
            yield

    def ensure_collection(self) -> None:
        from qdrant_client import models

        try:
            with self._client_scope():
                exists = self.client.collection_exists(self.collection_name)
                if not exists:
                    self.client.create_collection(
                        self.collection_name,
                        vectors_config=models.VectorParams(
                            size=self.vector_size,
                            distance=models.Distance.COSINE,
                        ),
                    )
                info = self.client.get_collection(self.collection_name)
        except Exception as exc:
            if isinstance(exc, (PermanentSyncError, RetryableSyncError)):
                raise
            _translate_qdrant_error(exc, "ensure_collection")

        vectors = info.config.params.vectors
        size = getattr(vectors, "size", None)
        if isinstance(vectors, dict):
            raise PermanentSyncError(
                "named vectors are not supported for the memory collection"
            )
        if size is not None and int(size) != self.vector_size:
            raise PermanentSyncError(
                f"collection vector size {size} does not match embedding "
                f"dimension {self.vector_size}"
            )

        if self.create_payload_indexes:
            for field_name in ("owner_id", "status", "scope"):
                try:
                    with self._client_scope():
                        self.client.create_payload_index(
                            self.collection_name,
                            field_name=field_name,
                            field_schema=models.PayloadSchemaType.KEYWORD,
                        )
                except Exception:
                    # Existing indexes and local-mode no-op warnings are safe.
                    pass

    def _payload(self, memory: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "memory_id": int(memory["memory_id"]),
            "owner_id": memory["owner_id"],
            "type": memory["type"],
            "scope": memory["scope"],
            "status": memory["status"],
            "importance": float(memory["importance"]),
            "confirmed_core": bool(memory["confirmed_core"]),
            "content_version": int(memory["content_version"]),
            "created_at": memory["created_at"],
            "updated_at": memory["updated_at"],
            "indexed_at": _utc_now_iso(),
        }

    def _cached_vector(self, memory_id: int, version: int) -> Optional[list[float]]:
        key = (memory_id, version)
        with self._cache_lock:
            vector = self._embedding_cache.get(key)
            if vector is None:
                return None
            self._embedding_cache.move_to_end(key)
            return list(vector)

    def _remember_vector(
        self, memory_id: int, version: int, vector: Sequence[float]
    ) -> None:
        key = (memory_id, version)
        with self._cache_lock:
            self._embedding_cache[key] = [float(value) for value in vector]
            self._embedding_cache.move_to_end(key)
            while len(self._embedding_cache) > self._embedding_cache_size:
                self._embedding_cache.popitem(last=False)

    def _forget_memory(self, memory_id: int) -> None:
        with self._cache_lock:
            for key in [key for key in self._embedding_cache if key[0] == memory_id]:
                self._embedding_cache.pop(key, None)

    def _validate_vector(self, vector: Sequence[float]) -> list[float]:
        values = [float(value) for value in vector]
        if len(values) != self.vector_size:
            raise PermanentSyncError(
                f"embedding dimension {len(values)} does not match "
                f"collection size {self.vector_size}"
            )
        return values

    def _retrieve_point(
        self,
        memory_id: int,
        *,
        with_vectors: bool,
    ) -> Optional[Any]:
        with self._client_scope():
            records = self.client.retrieve(
                collection_name=self.collection_name,
                ids=[memory_id],
                with_vectors=with_vectors,
                with_payload=True,
            )
        return records[0] if records else None

    # ------------------------------------------------------------------
    # VectorIndexAdapter protocol
    # ------------------------------------------------------------------
    def upsert(self, memory: Mapping[str, Any]) -> None:
        memory = _validate_memory(memory)
        memory_id = int(memory["memory_id"])
        version = int(memory["content_version"])

        if memory.get("status") == "archived":
            self.delete(memory_id)
            return

        try:
            existing = self._retrieve_point(memory_id, with_vectors=True)
        except Exception as exc:
            _translate_qdrant_error(exc, "upsert.retrieve")

        vector: Optional[list[float]] = None
        if existing is not None:
            existing_payload = dict(existing.payload or {})
            if existing_payload.get("owner_id") not in (None, memory["owner_id"]):
                raise PermanentSyncError(
                    "refusing to overwrite a vector owned by another owner"
                )
            if (
                int(existing_payload.get("content_version", -1)) == version
                and existing.vector is not None
            ):
                existing_vector = existing.vector
                if isinstance(existing_vector, dict):
                    existing_vector = next(iter(existing_vector.values()), None)
                if existing_vector is not None:
                    vector = self._validate_vector(existing_vector)

        if vector is None:
            vector = self._cached_vector(memory_id, version)
        if vector is None:
            embedded = self.embedding_service.embed_documents([memory["content"]])
            if len(embedded) != 1:
                raise PermanentSyncError("embedding service returned wrong batch size")
            vector = self._validate_vector(embedded[0])

        from qdrant_client import models

        point = models.PointStruct(
            id=memory_id,
            vector=vector,
            payload=self._payload(memory),
        )
        try:
            with self._client_scope():
                self.client.upsert(
                    collection_name=self.collection_name,
                    points=[point],
                    wait=True,
                )
        except Exception as exc:
            _translate_qdrant_error(exc, "upsert")
        self._remember_vector(memory_id, version, vector)

    def update_payload(self, memory: Mapping[str, Any]) -> None:
        memory = _validate_memory(memory)
        memory_id = int(memory["memory_id"])
        version = int(memory["content_version"])

        try:
            existing = self._retrieve_point(memory_id, with_vectors=False)
        except Exception as exc:
            _translate_qdrant_error(exc, "update_payload.retrieve")
        if existing is None:
            raise VectorPointMissingError("target vector point is missing")

        payload = dict(existing.payload or {})
        if payload.get("owner_id") != memory["owner_id"]:
            raise PermanentSyncError(
                "refusing to update a vector owned by another owner"
            )
        if int(payload.get("content_version", -1)) != version:
            raise VectorPointMissingError(
                "target vector content version is stale"
            )

        from qdrant_client import models

        try:
            with self._client_scope():
                self.client.set_payload(
                    collection_name=self.collection_name,
                    payload=self._payload(memory),
                    points=[memory_id],
                    wait=True,
                )
        except Exception as exc:
            _translate_qdrant_error(exc, "update_payload")

    def delete(self, memory_id: int) -> None:
        if type(memory_id) is not int or memory_id <= 0:
            raise ValueError("memory_id must be a positive integer")
        from qdrant_client import models

        try:
            with self._client_scope():
                self.client.delete(
                    collection_name=self.collection_name,
                    points_selector=models.PointIdsList(points=[memory_id]),
                    wait=True,
                )
        except Exception as exc:
            _translate_qdrant_error(exc, "delete")
        self._forget_memory(memory_id)

    # ------------------------------------------------------------------
    # Retrieval / health
    # ------------------------------------------------------------------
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
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("owner_id must be a non-empty string")
        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be a positive integer")
        if not allowed_statuses:
            return []
        if not allowed_scopes:
            return []
        vector = self._validate_vector(query_vector)

        from qdrant_client import models

        query_filter = models.Filter(
            must=[
                models.FieldCondition(
                    key="owner_id",
                    match=models.MatchValue(value=owner_id),
                ),
                models.FieldCondition(
                    key="status",
                    match=models.MatchAny(any=list(allowed_statuses)),
                ),
                models.FieldCondition(
                    key="scope",
                    match=models.MatchAny(any=list(allowed_scopes)),
                ),
            ]
        )
        try:
            with self._client_scope():
                if hasattr(self.client, "query_points"):
                    response = self.client.query_points(
                        collection_name=self.collection_name,
                        query=vector,
                        query_filter=query_filter,
                        limit=limit,
                        with_payload=True,
                        with_vectors=False,
                        score_threshold=score_threshold,
                    )
                    points = getattr(response, "points", response)
                else:  # pragma: no cover - compatibility for older clients
                    points = self.client.search(
                        collection_name=self.collection_name,
                        query_vector=vector,
                        query_filter=query_filter,
                        limit=limit,
                        with_payload=True,
                        with_vectors=False,
                        score_threshold=score_threshold,
                    )
        except Exception as exc:
            _translate_qdrant_error(exc, "search")

        hits: list[dict[str, Any]] = []
        for point in points:
            payload = dict(point.payload or {})
            hits.append({
                "memory_id": int(point.id),
                "score": float(point.score),
                "payload": payload,
            })
        return hits

    def health(self) -> dict[str, Any]:
        try:
            with self._client_scope():
                info = self.client.get_collection(self.collection_name)
                count = self.client.count(
                    self.collection_name, exact=True
                ).count
        except Exception as exc:
            _translate_qdrant_error(exc, "health")
        return {
            "collection": self.collection_name,
            "vector_size": self.vector_size,
            "points_count": int(count),
            "status": str(getattr(info, "status", "unknown")),
        }

    def count(self) -> int:
        with self._client_scope():
            return int(
                self.client.count(self.collection_name, exact=True).count
            )

    def close(self) -> None:
        if self._owns_client:
            try:
                with self._client_scope():
                    self.client.close()
            finally:
                self._owns_client = False


__all__ = [
    "DEFAULT_COLLECTION_NAME",
    "DEFAULT_LOCAL_PATH",
    "QdrantVectorIndexAdapter",
]

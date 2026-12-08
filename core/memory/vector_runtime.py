"""Unified configuration and lifecycle for the TianBao vector-memory runtime.

This module removes configuration drift between the Worker CLI, transport
adapter and future background service.  It does not start Qdrant, MiniCPM or
TTS; it only composes:

    MemoryStore -> Qwen3EmbeddingService -> QdrantVectorIndexAdapter
                -> VectorOutboxWorker

Qdrant mode resolution is explicit and deterministic:

    explicit http  -> requires TIANBAO_QDRANT_URL
    explicit local -> uses TIANBAO_QDRANT_LOCAL_PATH
    auto           -> http when a URL is configured, otherwise local

The API key is never included in repr/log/summary output.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

from .embedding_service import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_MAX_LENGTH,
    DEFAULT_MODEL_NAME,
    DEFAULT_QUERY_INSTRUCTION,
    EmbeddingService,
    Qwen3EmbeddingService,
)
from .memory_store import DEFAULT_DB_PATH, MemoryStore
from .outbox_worker import OutboxBatchResult, VectorOutboxWorker
from .qdrant_adapter import (
    DEFAULT_COLLECTION_NAME,
    DEFAULT_LOCAL_PATH,
    QdrantVectorIndexAdapter,
)

VALID_QDRANT_MODES = frozenset({"auto", "local", "http"})


class VectorMemoryConfigError(ValueError):
    """Invalid vector-memory service configuration."""


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise VectorMemoryConfigError(f"{name} must be an integer") from exc


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise VectorMemoryConfigError(f"{name} must be a number") from exc


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_str(name: str, default: str) -> str:
    raw = os.environ.get(name)
    return default if raw is None else raw


def _sanitize_url(value: str) -> str:
    """Remove credentials/query/fragment before logging a Qdrant URL."""

    if not value:
        return ""
    parsed = urlsplit(value)
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if parsed.port is not None:
        host = f"{host}:{parsed.port}"
    return urlunsplit((parsed.scheme, host, parsed.path, "", ""))


@dataclass(frozen=True)
class VectorMemoryConfig:
    """Validated configuration for one vector-memory service runtime."""

    db_path: str = str(DEFAULT_DB_PATH)

    qdrant_mode: str = "auto"
    qdrant_local_path: str = str(DEFAULT_LOCAL_PATH)
    qdrant_url: str = ""
    qdrant_api_key: Optional[str] = field(default=None, repr=False)
    qdrant_collection: str = DEFAULT_COLLECTION_NAME

    embedding_model: str = DEFAULT_MODEL_NAME
    embedding_device: str = "cpu"
    embedding_dtype: str = "auto"
    embedding_max_length: int = DEFAULT_MAX_LENGTH
    embedding_batch_size: int = DEFAULT_BATCH_SIZE
    embedding_local_only: bool = False
    embedding_cache_dir: Optional[str] = None
    embedding_query_instruction: Optional[str] = DEFAULT_QUERY_INSTRUCTION

    worker_batch_size: int = 20
    lease_seconds: float = 60.0
    heartbeat_interval_seconds: float = 20.0
    lock_retry_delay_seconds: float = 0.5
    max_attempts: int = 5
    retry_base_seconds: float = 2.0
    retry_max_seconds: float = 300.0
    poll_interval_seconds: float = 1.0

    def __post_init__(self) -> None:
        if not isinstance(self.db_path, str) or not self.db_path.strip():
            raise VectorMemoryConfigError("db_path must be non-empty")

        mode = self.qdrant_mode.strip().lower()
        if mode not in VALID_QDRANT_MODES:
            raise VectorMemoryConfigError(
                "qdrant_mode must be auto, local or http"
            )
        object.__setattr__(self, "qdrant_mode", mode)

        url = self.qdrant_url.strip() if isinstance(self.qdrant_url, str) else ""
        local = (
            self.qdrant_local_path.strip()
            if isinstance(self.qdrant_local_path, str)
            else ""
        )
        object.__setattr__(self, "qdrant_url", url)
        object.__setattr__(self, "qdrant_local_path", local)
        if self.resolved_qdrant_mode == "http":
            if not url:
                raise VectorMemoryConfigError(
                    "qdrant_url is required when qdrant_mode=http"
                )
            parsed_url = urlsplit(url)
            if parsed_url.scheme not in {"http", "https"} or not parsed_url.hostname:
                raise VectorMemoryConfigError(
                    "qdrant_url must be an http(s) URL with a host"
                )
        if self.resolved_qdrant_mode == "local" and not local:
            raise VectorMemoryConfigError(
                "qdrant_local_path is required when qdrant_mode=local"
            )

        if not isinstance(self.qdrant_collection, str) or not self.qdrant_collection.strip():
            raise VectorMemoryConfigError("qdrant_collection must be non-empty")
        object.__setattr__(
            self, "qdrant_collection", self.qdrant_collection.strip()
        )

        key = self.qdrant_api_key
        if key is not None:
            key = str(key).strip() or None
        object.__setattr__(self, "qdrant_api_key", key)

        if not isinstance(self.embedding_model, str) or not self.embedding_model.strip():
            raise VectorMemoryConfigError("embedding_model must be non-empty")
        if not isinstance(self.embedding_device, str) or not self.embedding_device.strip():
            raise VectorMemoryConfigError("embedding_device must be non-empty")
        if self.embedding_dtype not in {"auto", "float32", "float16", "bfloat16"}:
            raise VectorMemoryConfigError(
                "embedding_dtype must be auto/float32/float16/bfloat16"
            )
        if type(self.embedding_max_length) is not int or self.embedding_max_length < 8:
            raise VectorMemoryConfigError("embedding_max_length must be >= 8")
        if type(self.embedding_batch_size) is not int or self.embedding_batch_size < 1:
            raise VectorMemoryConfigError("embedding_batch_size must be positive")
        if type(self.embedding_local_only) is not bool:
            raise VectorMemoryConfigError("embedding_local_only must be boolean")
        if self.embedding_cache_dir is not None:
            object.__setattr__(
                self, "embedding_cache_dir", str(self.embedding_cache_dir)
            )
        instruction = self.embedding_query_instruction
        if instruction is not None:
            instruction = str(instruction).strip() or None
        object.__setattr__(self, "embedding_query_instruction", instruction)

        if type(self.worker_batch_size) is not int or self.worker_batch_size < 1:
            raise VectorMemoryConfigError("worker_batch_size must be positive")
        if type(self.max_attempts) is not int or self.max_attempts < 1:
            raise VectorMemoryConfigError("max_attempts must be positive")
        for name in (
            "lease_seconds",
            "heartbeat_interval_seconds",
            "retry_base_seconds",
            "retry_max_seconds",
            "poll_interval_seconds",
        ):
            value = getattr(self, name)
            if not isinstance(value, (int, float)) or float(value) <= 0:
                raise VectorMemoryConfigError(f"{name} must be positive")
        if self.lock_retry_delay_seconds < 0:
            raise VectorMemoryConfigError(
                "lock_retry_delay_seconds must be non-negative"
            )
        if float(self.heartbeat_interval_seconds) >= float(self.lease_seconds):
            raise VectorMemoryConfigError(
                "heartbeat_interval_seconds must be less than lease_seconds"
            )
        if float(self.retry_max_seconds) < float(self.retry_base_seconds):
            raise VectorMemoryConfigError(
                "retry_max_seconds must be >= retry_base_seconds"
            )

    @property
    def resolved_qdrant_mode(self) -> str:
        if self.qdrant_mode == "auto":
            return "http" if self.qdrant_url else "local"
        return self.qdrant_mode

    @property
    def uses_remote_qdrant(self) -> bool:
        return self.resolved_qdrant_mode == "http"

    @classmethod
    def from_env(cls, **overrides: Any) -> "VectorMemoryConfig":
        values: dict[str, Any] = {
            "db_path": _env_str("TIANBAO_MEMORY_DB", str(DEFAULT_DB_PATH)),
            "qdrant_mode": _env_str("TIANBAO_QDRANT_MODE", "auto"),
            "qdrant_local_path": _env_str(
                "TIANBAO_QDRANT_LOCAL_PATH", str(DEFAULT_LOCAL_PATH)
            ),
            "qdrant_url": _env_str("TIANBAO_QDRANT_URL", ""),
            "qdrant_api_key": os.environ.get("TIANBAO_QDRANT_API_KEY"),
            "qdrant_collection": _env_str(
                "TIANBAO_QDRANT_COLLECTION", DEFAULT_COLLECTION_NAME
            ),
            "embedding_model": _env_str(
                "TIANBAO_EMBEDDING_MODEL", DEFAULT_MODEL_NAME
            ),
            "embedding_device": _env_str(
                "TIANBAO_EMBEDDING_DEVICE", "cpu"
            ),
            "embedding_dtype": _env_str("TIANBAO_EMBEDDING_DTYPE", "auto"),
            "embedding_max_length": _env_int(
                "TIANBAO_EMBEDDING_MAX_LENGTH", DEFAULT_MAX_LENGTH
            ),
            "embedding_batch_size": _env_int(
                "TIANBAO_EMBEDDING_BATCH_SIZE", DEFAULT_BATCH_SIZE
            ),
            "embedding_local_only": _env_bool(
                "TIANBAO_EMBEDDING_LOCAL_ONLY", False
            ),
            "embedding_cache_dir": os.environ.get(
                "TIANBAO_EMBEDDING_CACHE_DIR"
            ),
            "embedding_query_instruction": (
                os.environ["TIANBAO_EMBEDDING_QUERY_INSTRUCTION"]
                if "TIANBAO_EMBEDDING_QUERY_INSTRUCTION" in os.environ
                else DEFAULT_QUERY_INSTRUCTION
            ),
            "worker_batch_size": _env_int("TIANBAO_OUTBOX_BATCH_SIZE", 20),
            "lease_seconds": _env_float("TIANBAO_OUTBOX_LEASE_SECONDS", 60.0),
            "heartbeat_interval_seconds": _env_float(
                "TIANBAO_OUTBOX_HEARTBEAT_SECONDS", 20.0
            ),
            "lock_retry_delay_seconds": _env_float(
                "TIANBAO_OUTBOX_LOCK_RETRY_SECONDS", 0.5
            ),
            "max_attempts": _env_int("TIANBAO_OUTBOX_MAX_ATTEMPTS", 5),
            "retry_base_seconds": _env_float(
                "TIANBAO_OUTBOX_RETRY_BASE_SECONDS", 2.0
            ),
            "retry_max_seconds": _env_float(
                "TIANBAO_OUTBOX_RETRY_MAX_SECONDS", 300.0
            ),
            "poll_interval_seconds": _env_float(
                "TIANBAO_VECTOR_POLL_SECONDS", 1.0
            ),
        }
        values.update(overrides)
        return cls(**values)

    def with_overrides(self, **overrides: Any) -> "VectorMemoryConfig":
        clean = {key: value for key, value in overrides.items() if value is not None}
        return replace(self, **clean)

    def safe_summary(self) -> dict[str, Any]:
        return {
            "db_path": self.db_path,
            "qdrant_mode": self.resolved_qdrant_mode,
            "qdrant_collection": self.qdrant_collection,
            "qdrant_url": _sanitize_url(self.qdrant_url) or None,
            "qdrant_local_path": (
                self.qdrant_local_path if not self.uses_remote_qdrant else None
            ),
            "qdrant_api_key_configured": bool(self.qdrant_api_key),
            "embedding_model": self.embedding_model,
            "embedding_device": self.embedding_device,
            "embedding_dtype": self.embedding_dtype,
            "embedding_max_length": self.embedding_max_length,
            "embedding_batch_size": self.embedding_batch_size,
            "embedding_local_only": self.embedding_local_only,
            "worker_batch_size": self.worker_batch_size,
            "lease_seconds": self.lease_seconds,
            "heartbeat_interval_seconds": self.heartbeat_interval_seconds,
            "lock_retry_delay_seconds": self.lock_retry_delay_seconds,
            "max_attempts": self.max_attempts,
            "retry_base_seconds": self.retry_base_seconds,
            "retry_max_seconds": self.retry_max_seconds,
            "poll_interval_seconds": self.poll_interval_seconds,
        }

    def build_store(self) -> MemoryStore:
        return MemoryStore(self.db_path)

    def build_embedding(self) -> Qwen3EmbeddingService:
        return Qwen3EmbeddingService(
            self.embedding_model,
            device=self.embedding_device,
            dtype=self.embedding_dtype,
            max_length=self.embedding_max_length,
            batch_size=self.embedding_batch_size,
            normalize=True,
            query_instruction=self.embedding_query_instruction,
            local_files_only=self.embedding_local_only,
            cache_dir=self.embedding_cache_dir,
        )

    def build_adapter(
        self,
        embedding: EmbeddingService,
    ) -> QdrantVectorIndexAdapter:
        if self.uses_remote_qdrant:
            return QdrantVectorIndexAdapter.from_url(
                self.qdrant_url,
                embedding,
                self.qdrant_collection,
                api_key=self.qdrant_api_key,
            )
        return QdrantVectorIndexAdapter.from_local(
            self.qdrant_local_path,
            embedding,
            self.qdrant_collection,
        )

    def build_worker(
        self,
        store: MemoryStore,
        adapter: Any,
    ) -> VectorOutboxWorker:
        return VectorOutboxWorker(
            store,
            adapter,
            batch_size=self.worker_batch_size,
            lease_seconds=self.lease_seconds,
            heartbeat_interval_seconds=self.heartbeat_interval_seconds,
            lock_retry_delay_seconds=self.lock_retry_delay_seconds,
            max_attempts=self.max_attempts,
            retry_base_seconds=self.retry_base_seconds,
            retry_max_seconds=self.retry_max_seconds,
        )


def outbox_status_counts(store: MemoryStore) -> dict[str, int]:
    """Return safe, content-free outbox status counts for health checks."""

    if not isinstance(store, MemoryStore):
        raise TypeError("store must be a MemoryStore")
    with store._infrastructure_transaction() as conn:
        rows = conn.execute(
            """
            SELECT status, COUNT(*) AS count
            FROM memory_vector_outbox
            GROUP BY status
            """
        ).fetchall()
    counts = {
        "pending": 0,
        "processing": 0,
        "completed": 0,
        "failed": 0,
    }
    for row in rows:
        status = row["status"]
        if status in counts:
            counts[status] = int(row["count"])
    counts["total"] = sum(
        counts[name] for name in ("pending", "processing", "completed", "failed")
    )
    return counts


class VectorMemoryRuntime:
    """Construct, run, stop and inspect the vector-memory data plane."""

    def __init__(
        self,
        config: Optional[VectorMemoryConfig] = None,
        *,
        store: Optional[MemoryStore] = None,
        embedding: Any = None,
        adapter: Any = None,
        worker: Optional[VectorOutboxWorker] = None,
    ) -> None:
        self.config = config or VectorMemoryConfig.from_env()
        if not isinstance(self.config, VectorMemoryConfig):
            raise TypeError("config must be a VectorMemoryConfig")
        self._store = store
        self._embedding = embedding
        self._adapter = adapter
        self._worker = worker

        self.store: Optional[MemoryStore] = None
        self.embedding: Any = None
        self.adapter: Any = None
        self.worker: Optional[VectorOutboxWorker] = None
        self._started = False

        self._owns_store = store is None
        self._owns_embedding = embedding is None
        self._owns_adapter = adapter is None
        self._owns_worker = worker is None
        self._stop_event = None

    @property
    def is_started(self) -> bool:
        return self._started

    def start(self) -> "VectorMemoryRuntime":
        if self._started:
            return self
        try:
            self.store = self._store or self.config.build_store()
            self.embedding = self._embedding or self.config.build_embedding()
            if hasattr(self.embedding, "load"):
                self.embedding.load()
            self.adapter = self._adapter or self.config.build_adapter(
                self.embedding
            )
            self.worker = self._worker or self.config.build_worker(
                self.store, self.adapter
            )
            self._started = True
            return self
        except BaseException:
            self.close()
            raise

    def _require_started(self) -> None:
        if not self._started:
            raise RuntimeError("VectorMemoryRuntime.start() has not been called")

    def run_once(self, limit: Optional[int] = None) -> OutboxBatchResult:
        self._require_started()
        assert self.worker is not None
        return self.worker.run_once(limit=limit)

    def run_until_idle(
        self,
        *,
        max_batches: int = 10,
        limit: Optional[int] = None,
    ) -> OutboxBatchResult:
        self._require_started()
        assert self.worker is not None
        return self.worker.run_until_idle(
            max_batches=max_batches,
            limit=limit,
        )

    def run_forever(
        self,
        stop_event: Any,
        *,
        max_batches: Optional[int] = None,
    ) -> OutboxBatchResult:
        """Run until stop_event is set; no memory content is logged."""

        self._require_started()
        if max_batches is not None and (
            type(max_batches) is not int or max_batches < 1
        ):
            raise ValueError("max_batches must be a positive integer or None")
        aggregate = OutboxBatchResult()
        batches = 0
        while not stop_event.is_set():
            batch = self.run_once()
            aggregate.merge(batch)
            batches += 1
            if max_batches is not None and batches >= max_batches:
                break
            if batch.claimed == 0:
                if stop_event.wait(self.config.poll_interval_seconds):
                    break
        return aggregate

    def stop(self) -> None:
        if self.worker is not None:
            self.worker.stop()

    def health(self) -> dict[str, Any]:
        self._require_started()
        assert self.store is not None
        adapter_health = None
        if self.adapter is not None and callable(
            getattr(self.adapter, "health", None)
        ):
            try:
                adapter_health = self.adapter.health()
            except Exception as exc:
                adapter_health = {
                    "error": type(exc).__name__,
                }
        embedding_info = None
        if callable(getattr(self.embedding, "info", None)):
            try:
                embedding_info = self.embedding.info()
            except Exception as exc:
                embedding_info = {"error": type(exc).__name__}
        return {
            "started": self._started,
            "config": self.config.safe_summary(),
            "embedding": embedding_info,
            "qdrant": adapter_health,
            "outbox": outbox_status_counts(self.store),
        }

    def close(self) -> None:
        if self._owns_worker and self.worker is not None:
            self.worker.stop()
        if self._owns_adapter and self.adapter is not None:
            try:
                self.adapter.close()
            except Exception:
                pass
        if self._owns_embedding and self.embedding is not None:
            try:
                self.embedding.unload()
            except Exception:
                pass
        if self._owns_store and self.store is not None:
            try:
                self.store.close()
            except Exception:
                pass
        self.store = None
        self.embedding = None
        self.adapter = None
        self.worker = None
        self._started = False

    def __enter__(self) -> "VectorMemoryRuntime":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


__all__ = [
    "VALID_QDRANT_MODES",
    "VectorMemoryConfig",
    "VectorMemoryConfigError",
    "VectorMemoryRuntime",
    "outbox_status_counts",
]

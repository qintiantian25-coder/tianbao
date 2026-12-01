"""Lease-based worker for the SQLite memory vector outbox.

Concurrency model
-----------------
* Event claims serialise SQLite bookkeeping, but not external Adapter calls.
* A durable per-memory sync lock (schema v3) serialises Adapter calls for the
  same ``memory_id`` across threads and processes.  Different memory ids can
  still be processed in parallel.
* A heartbeat renews both the memory lock and the event claim while a slow
  Embedding/Adapter call is running.  No SQLite transaction is held across the
  external call.
* If the worker nevertheless loses the memory lock (crash/hang/expired lease),
  the external write may still have happened.  The worker then rewrites its
  event, or inserts a new repair event, forcing a full final-state upsert or
  delete.  This provides eventual consistency; a process that dies with an
  in-flight request needs the periodic reconciliation described in the report.
"""

from __future__ import annotations

import math
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from .memory_store import MemoryNotFoundError, MemoryStore
from .vector_outbox import (
    OUTBOX_OPERATION_DELETE,
    OUTBOX_OPERATION_UPDATE_PAYLOAD,
    OUTBOX_OPERATION_UPSERT,
    SYNC_STATE_ABSENT,
    SYNC_STATE_PRESENT,
    OutboxError,
    OutboxEvent,
    PermanentSyncError,
    VectorIndexAdapter,
    VectorPointMissingError,
    VectorSyncError,
    enqueue_vector_event,
    format_utc_datetime,
    normalize_utc_datetime,
)

MAX_CLAIM_BATCH = 500
MAX_ATTEMPTS_LIMIT = 100


@dataclass
class OutboxBatchResult:
    claimed: int = 0
    completed: int = 0
    retried: int = 0
    failed: int = 0
    lease_lost: int = 0
    deferred: int = 0
    repair_scheduled: int = 0
    released: int = 0

    def merge(self, other: "OutboxBatchResult") -> None:
        self.claimed += other.claimed
        self.completed += other.completed
        self.retried += other.retried
        self.failed += other.failed
        self.lease_lost += other.lease_lost
        self.deferred += other.deferred
        self.repair_scheduled += other.repair_scheduled
        self.released += other.released

    def as_dict(self) -> dict[str, int]:
        return {
            "claimed": self.claimed,
            "completed": self.completed,
            "retried": self.retried,
            "failed": self.failed,
            "lease_lost": self.lease_lost,
            "deferred": self.deferred,
            "repair_scheduled": self.repair_scheduled,
            "released": self.released,
        }


@dataclass(frozen=True)
class _MemoryLock:
    memory_id: int
    owner_id: str
    event_id: int
    holder_token: str
    claim_token: str
    lease_seconds: float


@dataclass(frozen=True)
class _SyncPlan:
    operation: str
    index_state: str
    indexed_content_version: Optional[int]


@dataclass
class _HeartbeatHandle:
    lost: threading.Event
    stop_event: Optional[threading.Event] = None
    thread: Optional[threading.Thread] = None

    def stop(self) -> None:
        if self.stop_event is not None:
            self.stop_event.set()
        if self.thread is not None and self.thread.is_alive():
            self.thread.join()


def _safe_error_text(exc: BaseException) -> str:
    """Describe a failure without persisting arbitrary/private message text."""

    if isinstance(exc, VectorSyncError):
        detail = exc.safe_message.strip()
        text = f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
    else:
        # Unknown exception messages might include content; persist only type.
        text = type(exc).__name__
    return text[:200]


def _validate_positive_number(value: Any, field_name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be positive") from exc
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{field_name} must be positive")
    return number


def _validate_non_negative_number(value: Any, field_name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be non-negative") from exc
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{field_name} must be non-negative")
    return number


class VectorOutboxWorker:
    """Process pending outbox events with per-memory serialisation."""

    def __init__(
        self,
        store: MemoryStore,
        adapter: VectorIndexAdapter,
        *,
        worker_id: Optional[str] = None,
        batch_size: int = 20,
        lease_seconds: float = 60.0,
        max_attempts: int = 5,
        retry_base_seconds: float = 2.0,
        retry_max_seconds: float = 300.0,
        lock_retry_delay_seconds: float = 0.5,
        heartbeat_enabled: bool = True,
        heartbeat_interval_seconds: float = 20.0,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        if not isinstance(store, MemoryStore):
            raise TypeError("store must be a MemoryStore")
        if type(batch_size) is not int or not 1 <= batch_size <= MAX_CLAIM_BATCH:
            raise ValueError(
                f"batch_size must be an integer in [1, {MAX_CLAIM_BATCH}]"
            )
        if type(max_attempts) is not int or not 1 <= max_attempts <= MAX_ATTEMPTS_LIMIT:
            raise ValueError(
                f"max_attempts must be an integer in [1, {MAX_ATTEMPTS_LIMIT}]"
            )
        if worker_id is None:
            worker_id = f"worker-{uuid.uuid4().hex}"
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id must be a non-empty string")
        if now_fn is not None and not callable(now_fn):
            raise TypeError("now_fn must be callable")
        if type(heartbeat_enabled) is not bool:
            raise TypeError("heartbeat_enabled must be a boolean")

        lease_seconds = _validate_positive_number(lease_seconds, "lease_seconds")
        retry_base_seconds = _validate_positive_number(
            retry_base_seconds, "retry_base_seconds"
        )
        retry_max_seconds = _validate_positive_number(
            retry_max_seconds, "retry_max_seconds"
        )
        lock_retry_delay_seconds = _validate_non_negative_number(
            lock_retry_delay_seconds, "lock_retry_delay_seconds"
        )
        heartbeat_interval_seconds = _validate_positive_number(
            heartbeat_interval_seconds, "heartbeat_interval_seconds"
        )
        if retry_max_seconds < retry_base_seconds:
            raise ValueError(
                "retry_max_seconds must be greater than or equal to "
                "retry_base_seconds"
            )
        if heartbeat_enabled and heartbeat_interval_seconds >= lease_seconds:
            raise ValueError(
                "heartbeat_interval_seconds must be less than lease_seconds"
            )
        for method_name in ("upsert", "update_payload", "delete"):
            if not callable(getattr(adapter, method_name, None)):
                raise TypeError(
                    f"adapter must implement {method_name}(...)"
                )

        self.store = store
        self.adapter = adapter
        self.worker_id = worker_id
        self.batch_size = batch_size
        self.lease_seconds = lease_seconds
        self.max_attempts = max_attempts
        self.retry_base_seconds = retry_base_seconds
        self.retry_max_seconds = retry_max_seconds
        self.lock_retry_delay_seconds = lock_retry_delay_seconds
        self.heartbeat_enabled = heartbeat_enabled
        self.heartbeat_interval_seconds = heartbeat_interval_seconds
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._stop_event = threading.Event()

    # ------------------------------------------------------------------
    # Clock/control
    # ------------------------------------------------------------------
    def _now(self) -> datetime:
        return normalize_utc_datetime(self._now_fn(), "now_fn result")

    def _now_text(self) -> str:
        return format_utc_datetime(self._now(), "now")

    def stop(self) -> None:
        """Request a graceful stop after the current event finishes."""

        self._stop_event.set()

    def clear_stop(self) -> None:
        self._stop_event.clear()

    @property
    def is_stopped(self) -> bool:
        return self._stop_event.is_set()

    # ------------------------------------------------------------------
    # Claiming and lease recovery
    # ------------------------------------------------------------------
    def _resolve_limit(self, limit: Optional[int]) -> int:
        if limit is None:
            return self.batch_size
        if type(limit) is not int or not 1 <= limit <= MAX_CLAIM_BATCH:
            raise ValueError(
                f"limit must be an integer in [1, {MAX_CLAIM_BATCH}]"
            )
        return limit

    def _recover_expired_locked(self, conn: Any, now_text: str) -> None:
        conn.execute(
            """
            UPDATE memory_vector_outbox
            SET status = CASE
                    WHEN attempts >= ? THEN 'failed'
                    ELSE 'pending'
                END,
                processed_at = CASE
                    WHEN attempts >= ? THEN ?
                    ELSE NULL
                END,
                next_retry_at = ?,
                last_error = CASE
                    WHEN attempts >= ? THEN 'lease expired after max attempts'
                    ELSE 'lease expired; retrying'
                END,
                claimed_at = NULL,
                claimed_by = NULL,
                claim_token = NULL,
                lease_expires_at = NULL
            WHERE status = 'processing'
              AND lease_expires_at <= ?
            """,
            (
                self.max_attempts,
                self.max_attempts,
                now_text,
                now_text,
                self.max_attempts,
                now_text,
            ),
        )
        conn.execute(
            """
            UPDATE memory_vector_outbox
            SET status = 'failed',
                processed_at = ?,
                next_retry_at = ?,
                last_error = 'max attempts exhausted',
                claimed_at = NULL,
                claimed_by = NULL,
                claim_token = NULL,
                lease_expires_at = NULL
            WHERE status = 'pending'
              AND attempts >= ?
            """,
            (now_text, now_text, self.max_attempts),
        )

    def claim_batch(self, limit: Optional[int] = None) -> list[OutboxEvent]:
        """Atomically claim up to ``limit`` events.

        Events whose memory currently has an active per-memory sync lock are
        skipped, so two workers do not even start processing different events
        for the same memory at the same time.
        """

        if self._stop_event.is_set():
            return []

        limit = self._resolve_limit(limit)
        now = self._now()
        now_text = format_utc_datetime(now, "now")
        lease_until = format_utc_datetime(
            now + timedelta(seconds=self.lease_seconds),
            "lease_expires_at",
        )
        claim_token = uuid.uuid4().hex

        with self.store._infrastructure_transaction() as conn:
            self._recover_expired_locked(conn, now_text)
            rows = conn.execute(
                """
                SELECT o.event_id
                FROM memory_vector_outbox AS o
                WHERE o.status = 'pending'
                  AND o.next_retry_at <= ?
                  AND NOT EXISTS (
                      SELECT 1
                      FROM memory_vector_sync_locks AS l
                      WHERE l.memory_id = o.memory_id
                        AND l.lease_expires_at > ?
                  )
                ORDER BY o.event_id
                LIMIT ?
                """,
                (now_text, now_text, limit),
            ).fetchall()
            event_ids = [int(row[0]) for row in rows]
            if not event_ids:
                return []

            placeholders = ", ".join("?" for _ in event_ids)
            cursor = conn.execute(
                f"""
                UPDATE memory_vector_outbox
                SET status = 'processing',
                    attempts = attempts + 1,
                    claimed_at = ?,
                    claimed_by = ?,
                    claim_token = ?,
                    lease_expires_at = ?
                WHERE event_id IN ({placeholders})
                  AND status = 'pending'
                """,
                (
                    now_text,
                    self.worker_id,
                    claim_token,
                    lease_until,
                    *event_ids,
                ),
            )
            if cursor.rowcount != len(event_ids):
                raise OutboxError("concurrent outbox claim conflict")

            claimed_rows = conn.execute(
                """
                SELECT *
                FROM memory_vector_outbox
                WHERE claim_token = ?
                  AND status = 'processing'
                ORDER BY event_id
                """,
                (claim_token,),
            ).fetchall()

        return [OutboxEvent.from_row(row) for row in claimed_rows]

    def _load_claim(
        self,
        event: OutboxEvent,
        *,
        now_text: Optional[str] = None,
    ) -> Optional[OutboxEvent]:
        now_text = now_text or self._now_text()
        with self.store._infrastructure_transaction() as conn:
            row = conn.execute(
                """
                SELECT *
                FROM memory_vector_outbox
                WHERE event_id = ?
                  AND status = 'processing'
                  AND claimed_by = ?
                  AND claim_token = ?
                  AND lease_expires_at > ?
                """,
                (
                    event.event_id,
                    self.worker_id,
                    event.claim_token,
                    now_text,
                ),
            ).fetchone()
        return OutboxEvent.from_row(row) if row is not None else None

    # ------------------------------------------------------------------
    # Per-memory lock and heartbeat
    # ------------------------------------------------------------------
    def _try_acquire_memory_lock(
        self,
        event: OutboxEvent,
    ) -> Optional[_MemoryLock]:
        now = self._now()
        now_text = format_utc_datetime(now, "now")
        lease_until = format_utc_datetime(
            now + timedelta(seconds=self.lease_seconds),
            "lease_expires_at",
        )
        holder_token = uuid.uuid4().hex

        with self.store._infrastructure_transaction() as conn:
            row = conn.execute(
                """
                SELECT owner_id, lease_expires_at
                FROM memory_vector_sync_locks
                WHERE memory_id = ?
                """,
                (event.memory_id,),
            ).fetchone()
            if row is not None and row["lease_expires_at"] > now_text:
                return None

            conn.execute(
                """
                INSERT INTO memory_vector_sync_locks (
                    memory_id, owner_id, holder_id, holder_token,
                    acquired_at, heartbeat_at, lease_expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(memory_id) DO UPDATE SET
                    owner_id = excluded.owner_id,
                    holder_id = excluded.holder_id,
                    holder_token = excluded.holder_token,
                    acquired_at = excluded.acquired_at,
                    heartbeat_at = excluded.heartbeat_at,
                    lease_expires_at = excluded.lease_expires_at
                """,
                (
                    event.memory_id,
                    event.owner_id,
                    self.worker_id,
                    holder_token,
                    now_text,
                    now_text,
                    lease_until,
                ),
            )

        return _MemoryLock(
            memory_id=event.memory_id,
            owner_id=event.owner_id,
            event_id=event.event_id,
            holder_token=holder_token,
            claim_token=event.claim_token,
            lease_seconds=self.lease_seconds,
        )

    def _renew_lock_and_claim(self, lock: _MemoryLock) -> bool:
        now = self._now()
        now_text = format_utc_datetime(now, "now")
        lease_until = format_utc_datetime(
            now + timedelta(seconds=lock.lease_seconds),
            "lease_expires_at",
        )
        with self.store._infrastructure_transaction() as conn:
            lock_cursor = conn.execute(
                """
                UPDATE memory_vector_sync_locks
                SET heartbeat_at = ?,
                    lease_expires_at = ?
                WHERE memory_id = ?
                  AND holder_token = ?
                  AND lease_expires_at > ?
                """,
                (
                    now_text,
                    lease_until,
                    lock.memory_id,
                    lock.holder_token,
                    now_text,
                ),
            )
            if lock_cursor.rowcount != 1:
                return False

            claim_cursor = conn.execute(
                """
                UPDATE memory_vector_outbox
                SET lease_expires_at = ?
                WHERE event_id = ?
                  AND status = 'processing'
                  AND claimed_by = ?
                  AND claim_token = ?
                  AND lease_expires_at > ?
                """,
                (
                    lease_until,
                    lock.event_id,
                    self.worker_id,
                    lock.claim_token,
                    now_text,
                ),
            )
            return claim_cursor.rowcount == 1

    def _release_memory_lock(self, lock: _MemoryLock) -> bool:
        try:
            with self.store._infrastructure_transaction() as conn:
                cursor = conn.execute(
                    """
                    DELETE FROM memory_vector_sync_locks
                    WHERE memory_id = ?
                      AND holder_token = ?
                    """,
                    (lock.memory_id, lock.holder_token),
                )
                return cursor.rowcount == 1
        except Exception:
            # The lease will expire; never mask the event outcome with a
            # secondary lock-release failure.
            return False

    def _start_heartbeat(self, lock: _MemoryLock) -> _HeartbeatHandle:
        lost = threading.Event()
        if not self.heartbeat_enabled:
            return _HeartbeatHandle(lost=lost)

        stop_event = threading.Event()

        def heartbeat_loop() -> None:
            while not stop_event.wait(self.heartbeat_interval_seconds):
                try:
                    if not self._renew_lock_and_claim(lock):
                        lost.set()
                        return
                except Exception:
                    lost.set()
                    return

        thread = threading.Thread(
            target=heartbeat_loop,
            name=f"outbox-heartbeat-{lock.memory_id}",
            daemon=True,
        )
        thread.start()
        return _HeartbeatHandle(
            lost=lost,
            stop_event=stop_event,
            thread=thread,
        )

    @staticmethod
    def _stop_heartbeat(heartbeat: _HeartbeatHandle) -> None:
        heartbeat.stop()

    # ------------------------------------------------------------------
    # Planning and adapter execution
    # ------------------------------------------------------------------
    def _load_latest_memory(
        self,
        event: OutboxEvent,
    ) -> Optional[dict[str, Any]]:
        try:
            return self.store.get_memory(event.memory_id, event.owner_id)
        except MemoryNotFoundError:
            with self.store._infrastructure_transaction() as conn:
                row = conn.execute(
                    "SELECT owner_id FROM memories WHERE memory_id = ?",
                    (event.memory_id,),
                ).fetchone()
            if row is not None:
                raise PermanentSyncError("event owner does not own memory")
            return None

    def _plan_sync(
        self,
        event: OutboxEvent,
        memory: Optional[dict[str, Any]],
    ) -> _SyncPlan:
        if memory is None or memory.get("status") == "archived":
            return _SyncPlan(
                operation=OUTBOX_OPERATION_DELETE,
                index_state=SYNC_STATE_ABSENT,
                indexed_content_version=None,
            )

        content_version = int(memory["content_version"])
        if event.operation == OUTBOX_OPERATION_UPSERT:
            return _SyncPlan(
                operation=OUTBOX_OPERATION_UPSERT,
                index_state=SYNC_STATE_PRESENT,
                indexed_content_version=content_version,
            )
        if event.operation == OUTBOX_OPERATION_DELETE:
            # A stale delete (e.g. archive followed by restore) must restore
            # the latest active state, not remove it.
            return _SyncPlan(
                operation=OUTBOX_OPERATION_UPSERT,
                index_state=SYNC_STATE_PRESENT,
                indexed_content_version=content_version,
            )
        if event.operation != OUTBOX_OPERATION_UPDATE_PAYLOAD:
            raise PermanentSyncError("unknown outbox operation")

        with self.store._infrastructure_transaction() as conn:
            state_row = conn.execute(
                """
                SELECT owner_id, index_state, indexed_content_version
                FROM memory_vector_sync_state
                WHERE memory_id = ?
                """,
                (event.memory_id,),
            ).fetchone()
            unfinished_creation = conn.execute(
                """
                SELECT 1
                FROM memory_vector_outbox
                WHERE memory_id = ?
                  AND event_id <> ?
                  AND operation IN ('upsert', 'delete')
                  AND status IN ('pending', 'processing')
                LIMIT 1
                """,
                (event.memory_id, event.event_id),
            ).fetchone()

        state_matches = (
            state_row is not None
            and state_row["owner_id"] == event.owner_id
            and state_row["index_state"] == SYNC_STATE_PRESENT
            and int(state_row["indexed_content_version"]) == content_version
        )
        if state_matches and unfinished_creation is None:
            return _SyncPlan(
                operation=OUTBOX_OPERATION_UPDATE_PAYLOAD,
                index_state=SYNC_STATE_PRESENT,
                indexed_content_version=content_version,
            )

        # No known vector, stale vector, or an unfinished create/delete event:
        # rebuilding from the latest SQLite state is the safe fallback.
        return _SyncPlan(
            operation=OUTBOX_OPERATION_UPSERT,
            index_state=SYNC_STATE_PRESENT,
            indexed_content_version=content_version,
        )

    def _execute_sync(
        self,
        event: OutboxEvent,
        plan: _SyncPlan,
        memory: Optional[dict[str, Any]],
    ) -> None:
        if plan.operation == OUTBOX_OPERATION_DELETE:
            self.adapter.delete(event.memory_id)
            return
        if memory is None:
            raise PermanentSyncError("cannot upsert a missing memory")
        if plan.operation == OUTBOX_OPERATION_UPSERT:
            self.adapter.upsert(memory)
            return
        if plan.operation == OUTBOX_OPERATION_UPDATE_PAYLOAD:
            try:
                self.adapter.update_payload(memory)
            except VectorPointMissingError:
                # Optional adapter hint for externally inconsistent indexes;
                # the durable state table is the primary safeguard.
                self.adapter.upsert(memory)
            return
        raise PermanentSyncError("unknown sync operation")

    def _write_sync_state(
        self,
        conn: Any,
        event: OutboxEvent,
        plan: _SyncPlan,
        now_text: str,
    ) -> None:
        if plan.index_state == SYNC_STATE_PRESENT:
            version = plan.indexed_content_version
            if type(version) is not int or version < 1:
                raise OutboxError("present sync state requires a content version")
        else:
            version = None

        conn.execute(
            """
            INSERT INTO memory_vector_sync_state (
                memory_id, owner_id, index_state, indexed_content_version,
                last_event_id, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(memory_id) DO UPDATE SET
                owner_id = excluded.owner_id,
                index_state = excluded.index_state,
                indexed_content_version = excluded.indexed_content_version,
                last_event_id = excluded.last_event_id,
                updated_at = excluded.updated_at
            """,
            (
                event.memory_id,
                event.owner_id,
                plan.index_state,
                version,
                event.event_id,
                now_text,
            ),
        )

    # ------------------------------------------------------------------
    # Completion/failure/repair
    # ------------------------------------------------------------------
    def _mark_completed(
        self,
        event: OutboxEvent,
        plan: _SyncPlan,
    ) -> bool:
        now_text = self._now_text()
        with self.store._infrastructure_transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE memory_vector_outbox
                SET status = 'completed',
                    processed_at = ?,
                    next_retry_at = ?,
                    last_error = NULL,
                    claimed_at = NULL,
                    claimed_by = NULL,
                    claim_token = NULL,
                    lease_expires_at = NULL
                WHERE event_id = ?
                  AND status = 'processing'
                  AND claimed_by = ?
                  AND claim_token = ?
                  AND lease_expires_at > ?
                """,
                (
                    now_text,
                    now_text,
                    event.event_id,
                    self.worker_id,
                    event.claim_token,
                    now_text,
                ),
            )
            if cursor.rowcount != 1:
                # The worker no longer owns valid execution rights.  In
                # particular, never publish a sync_state success marker for
                # an event this worker failed to confirm.
                return False
            self._write_sync_state(conn, event, plan, now_text)
            return True

    def _retry_delay_seconds(self, attempts: int) -> float:
        exponent = max(0, attempts - 1)
        return min(
            self.retry_max_seconds,
            self.retry_base_seconds * (2 ** exponent),
        )

    def _mark_failed(
        self,
        event: OutboxEvent,
        exc: BaseException,
        *,
        permanent: bool,
    ) -> str:
        now = self._now()
        now_text = format_utc_datetime(now, "now")
        error_text = _safe_error_text(exc)
        terminal = permanent or event.attempts >= self.max_attempts

        with self.store._infrastructure_transaction() as conn:
            if terminal:
                cursor = conn.execute(
                    """
                    UPDATE memory_vector_outbox
                    SET status = 'failed',
                        processed_at = ?,
                        next_retry_at = ?,
                        last_error = ?,
                        claimed_at = NULL,
                        claimed_by = NULL,
                        claim_token = NULL,
                        lease_expires_at = NULL
                    WHERE event_id = ?
                      AND status = 'processing'
                      AND claimed_by = ?
                      AND claim_token = ?
                      AND lease_expires_at > ?
                    """,
                    (
                        now_text,
                        now_text,
                        error_text,
                        event.event_id,
                        self.worker_id,
                        event.claim_token,
                        now_text,
                    ),
                )
                return "failed" if cursor.rowcount == 1 else "lease_lost"

            retry_at = format_utc_datetime(
                now + timedelta(
                    seconds=self._retry_delay_seconds(event.attempts)
                ),
                "next_retry_at",
            )
            cursor = conn.execute(
                """
                UPDATE memory_vector_outbox
                SET status = 'pending',
                    processed_at = NULL,
                    next_retry_at = ?,
                    last_error = ?,
                    claimed_at = NULL,
                    claimed_by = NULL,
                    claim_token = NULL,
                    lease_expires_at = NULL
                WHERE event_id = ?
                  AND status = 'processing'
                  AND claimed_by = ?
                  AND claim_token = ?
                  AND lease_expires_at > ?
                """,
                (
                    retry_at,
                    error_text,
                    event.event_id,
                    self.worker_id,
                    event.claim_token,
                    now_text,
                ),
            )
            return "retried" if cursor.rowcount == 1 else "lease_lost"

    def _schedule_repair(self, event: OutboxEvent) -> bool:
        """Force a future final-state upsert/delete after a lost memory lock."""

        with self.store._infrastructure_transaction() as conn:
            row = conn.execute(
                """
                SELECT owner_id, status, content_version
                FROM memories
                WHERE memory_id = ?
                """,
                (event.memory_id,),
            ).fetchone()

        if row is not None and row["owner_id"] != event.owner_id:
            return False

        if row is None:
            operation = OUTBOX_OPERATION_DELETE
            owner_id = event.owner_id
            content_version = event.content_version
        elif row["status"] == "archived":
            operation = OUTBOX_OPERATION_DELETE
            owner_id = row["owner_id"]
            content_version = int(row["content_version"])
        else:
            operation = OUTBOX_OPERATION_UPSERT
            owner_id = row["owner_id"]
            content_version = int(row["content_version"])

        now_text = self._now_text()
        with self.store._infrastructure_transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE memory_vector_outbox
                SET operation = ?,
                    content_version = ?,
                    status = 'pending',
                    attempts = 0,
                    processed_at = NULL,
                    next_retry_at = ?,
                    last_error = 'lease lost; repair scheduled',
                    claimed_at = NULL,
                    claimed_by = NULL,
                    claim_token = NULL,
                    lease_expires_at = NULL
                WHERE event_id = ?
                  AND status = 'processing'
                  AND claim_token = ?
                """,
                (
                    operation,
                    content_version,
                    now_text,
                    event.event_id,
                    event.claim_token,
                ),
            )
            if cursor.rowcount != 1:
                enqueue_vector_event(
                    conn,
                    memory_id=event.memory_id,
                    owner_id=owner_id,
                    operation=operation,
                    content_version=content_version,
                    created_at=now_text,
                )

            # A stale external write may now exist.  Invalidate the cached
            # index state so a later update_payload event also falls back to
            # a full upsert until the repair event completes.
            conn.execute(
                """
                INSERT INTO memory_vector_sync_state (
                    memory_id, owner_id, index_state,
                    indexed_content_version, last_event_id, updated_at
                ) VALUES (?, ?, 'absent', NULL, ?, ?)
                ON CONFLICT(memory_id) DO UPDATE SET
                    owner_id = excluded.owner_id,
                    index_state = 'absent',
                    indexed_content_version = NULL,
                    last_event_id = excluded.last_event_id,
                    updated_at = excluded.updated_at
                """,
                (
                    event.memory_id,
                    owner_id,
                    event.event_id,
                    now_text,
                ),
            )
            return True

    def _repair_outcome(self, event: OutboxEvent) -> str:
        if self._schedule_repair(event):
            return "repair_scheduled"
        return "lease_lost"

    # ------------------------------------------------------------------
    # Processing
    # ------------------------------------------------------------------
    def process_claimed_event(self, event: OutboxEvent) -> str:
        """Process one event already claimed by this worker.

        Returns ``completed``, ``retried``, ``failed``, ``deferred``,
        ``repair_scheduled`` or ``lease_lost``.
        """

        if not isinstance(event, OutboxEvent):
            raise TypeError("event must be an OutboxEvent")

        current = self._load_claim(event)
        if current is None:
            return "lease_lost"

        memory_lock = self._try_acquire_memory_lock(current)
        if memory_lock is None:
            released = self.release_claimed_event(
                current,
                reason="memory sync busy; retrying",
                retry_delay_seconds=self.lock_retry_delay_seconds,
            )
            return "deferred" if released else "lease_lost"

        heartbeat = self._start_heartbeat(memory_lock)
        try:
            current = self._load_claim(event)
            if current is None or heartbeat.lost.is_set():
                return "lease_lost"

            try:
                memory = self._load_latest_memory(current)
                plan = self._plan_sync(current, memory)
            except Exception as exc:
                self._stop_heartbeat(heartbeat)
                if not self._renew_lock_and_claim(memory_lock):
                    return "lease_lost"
                permanent = isinstance(exc, PermanentSyncError)
                return self._mark_failed(current, exc, permanent=permanent)

            try:
                self._execute_sync(current, plan, memory)
            except PermanentSyncError as exc:
                self._stop_heartbeat(heartbeat)
                if self._renew_lock_and_claim(memory_lock):
                    return self._mark_failed(current, exc, permanent=True)
                return self._repair_outcome(current)
            except Exception as exc:
                self._stop_heartbeat(heartbeat)
                permanent = (
                    isinstance(exc, VectorSyncError)
                    and not exc.retryable
                )
                if self._renew_lock_and_claim(memory_lock):
                    return self._mark_failed(
                        current, exc, permanent=permanent
                    )
                return self._repair_outcome(current)

            self._stop_heartbeat(heartbeat)
            if (
                heartbeat.lost.is_set()
                or not self._renew_lock_and_claim(memory_lock)
            ):
                return self._repair_outcome(current)
            if self._mark_completed(current, plan):
                return "completed"
            return self._repair_outcome(current)
        finally:
            self._stop_heartbeat(heartbeat)
            self._release_memory_lock(memory_lock)

    # ------------------------------------------------------------------
    # Batch execution / graceful stop
    # ------------------------------------------------------------------
    def release_claimed_event(
        self,
        event: OutboxEvent,
        reason: str = "worker stopped before processing",
        *,
        retry_delay_seconds: float = 0.0,
    ) -> bool:
        """Return an unprocessed claimed event to the queue without consuming
        an attempt."""

        delay = _validate_non_negative_number(
            retry_delay_seconds, "retry_delay_seconds"
        )
        now = self._now()
        next_retry = format_utc_datetime(
            now + timedelta(seconds=delay),
            "next_retry_at",
        )
        safe_reason = str(reason)[:200]
        with self.store._infrastructure_transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE memory_vector_outbox
                SET status = 'pending',
                    attempts = CASE
                        WHEN attempts > 0 THEN attempts - 1
                        ELSE 0
                    END,
                    processed_at = NULL,
                    next_retry_at = ?,
                    last_error = ?,
                    claimed_at = NULL,
                    claimed_by = NULL,
                    claim_token = NULL,
                    lease_expires_at = NULL
                WHERE event_id = ?
                  AND status = 'processing'
                  AND claim_token = ?
                """,
                (next_retry, safe_reason, event.event_id, event.claim_token),
            )
            return cursor.rowcount == 1

    @staticmethod
    def _record_result(result: OutboxBatchResult, outcome: str) -> None:
        if outcome == "completed":
            result.completed += 1
        elif outcome == "retried":
            result.retried += 1
        elif outcome == "failed":
            result.failed += 1
        elif outcome == "lease_lost":
            result.lease_lost += 1
        elif outcome == "deferred":
            result.deferred += 1
        elif outcome == "repair_scheduled":
            result.repair_scheduled += 1
        else:
            raise OutboxError(f"unknown worker outcome: {outcome}")

    def run_once(self, limit: Optional[int] = None) -> OutboxBatchResult:
        """Claim and process one finite batch, honouring graceful stop."""

        result = OutboxBatchResult()
        if self._stop_event.is_set():
            return result

        events = self.claim_batch(limit)
        result.claimed = len(events)
        for index, event in enumerate(events):
            if self._stop_event.is_set():
                for remaining in events[index:]:
                    if self.release_claimed_event(remaining):
                        result.released += 1
                    else:
                        result.lease_lost += 1
                break
            outcome = self.process_claimed_event(event)
            self._record_result(result, outcome)
        return result

    def run_until_idle(
        self,
        *,
        max_batches: int = 10,
        limit: Optional[int] = None,
    ) -> OutboxBatchResult:
        """Run a bounded number of batches until no events are claimed."""

        if type(max_batches) is not int or max_batches < 1:
            raise ValueError("max_batches must be a positive integer")

        aggregate = OutboxBatchResult()
        for _ in range(max_batches):
            if self._stop_event.is_set():
                break
            batch = self.run_once(limit)
            aggregate.merge(batch)
            if batch.claimed == 0:
                break
        return aggregate


OutboxWorker = VectorOutboxWorker

__all__ = [
    "MAX_ATTEMPTS_LIMIT",
    "MAX_CLAIM_BATCH",
    "OutboxBatchResult",
    "OutboxWorker",
    "VectorOutboxWorker",
]

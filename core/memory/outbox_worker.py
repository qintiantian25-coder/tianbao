"""Lease-based worker for the SQLite memory vector outbox.

The worker never calls an adapter while holding a SQLite write transaction.
It claims a small batch atomically, reads the latest authoritative memory from
SQLite, performs the external sync, then records success/failure in a short
follow-up transaction.  A crashed worker leaves a lease that another worker can
recover.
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
    OutboxError,
    OutboxEvent,
    PermanentSyncError,
    VectorIndexAdapter,
    VectorSyncError,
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
    released: int = 0

    def merge(self, other: "OutboxBatchResult") -> None:
        self.claimed += other.claimed
        self.completed += other.completed
        self.retried += other.retried
        self.failed += other.failed
        self.lease_lost += other.lease_lost
        self.released += other.released

    def as_dict(self) -> dict[str, int]:
        return {
            "claimed": self.claimed,
            "completed": self.completed,
            "retried": self.retried,
            "failed": self.failed,
            "lease_lost": self.lease_lost,
            "released": self.released,
        }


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


class VectorOutboxWorker:
    """Process pending outbox events with atomic claims and leases."""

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

        lease_seconds = _validate_positive_number(lease_seconds, "lease_seconds")
        retry_base_seconds = _validate_positive_number(
            retry_base_seconds, "retry_base_seconds"
        )
        retry_max_seconds = _validate_positive_number(
            retry_max_seconds, "retry_max_seconds"
        )
        if retry_max_seconds < retry_base_seconds:
            raise ValueError(
                "retry_max_seconds must be greater than or equal to "
                "retry_base_seconds"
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
        """Allow reuse after a graceful stop (useful for tests/restarts)."""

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
        # A crashed worker leaves status='processing'.  Once the lease expires,
        # put it back in the queue (or fail it after the attempt budget).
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
        """Atomically claim up to ``limit`` eligible events.

        Expired leases are recovered in the same transaction before new work is
        selected.  The returned events are owned through a unique claim token.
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
                SELECT event_id
                FROM memory_vector_outbox
                WHERE status = 'pending'
                  AND next_retry_at <= ?
                ORDER BY event_id
                LIMIT ?
                """,
                (now_text, limit),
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
    # Processing
    # ------------------------------------------------------------------
    def _load_latest_memory(
        self,
        event: OutboxEvent,
    ) -> Optional[dict[str, Any]]:
        """Read the owner-scoped authoritative row for an event.

        If the row is absent, a delete is required.  If a row exists but does
        not belong to the event's owner, the event is corrupt and must never
        delete another owner's vector.
        """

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

    def _sync_current_state(
        self,
        event: OutboxEvent,
        memory: Optional[dict[str, Any]],
    ) -> None:
        if memory is None or memory.get("status") == "archived":
            # The authoritative row is gone or archived.  Delete is idempotent
            # and provides defense-in-depth even before a future RAG filter.
            self.adapter.delete(event.memory_id)
            return

        if event.operation == OUTBOX_OPERATION_DELETE:
            # A stale delete event (e.g. archive followed by restore) must not
            # remove the currently active memory.  The latest state wins.
            self.adapter.upsert(memory)
        elif event.operation == OUTBOX_OPERATION_UPSERT:
            self.adapter.upsert(memory)
        elif event.operation == OUTBOX_OPERATION_UPDATE_PAYLOAD:
            self.adapter.update_payload(memory)
        else:
            raise PermanentSyncError("unknown outbox operation")

    def _mark_completed(self, event: OutboxEvent) -> bool:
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
                  AND claim_token = ?
                """,
                (now_text, now_text, event.event_id, event.claim_token),
            )
            return cursor.rowcount == 1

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
                      AND claim_token = ?
                    """,
                    (now_text, now_text, error_text, event.event_id, event.claim_token),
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
                  AND claim_token = ?
                """,
                (retry_at, error_text, event.event_id, event.claim_token),
            )
            return "retried" if cursor.rowcount == 1 else "lease_lost"

    def process_claimed_event(self, event: OutboxEvent) -> str:
        """Process one event already claimed by this worker.

        Returns one of ``completed``, ``retried``, ``failed`` or
        ``lease_lost``.  The adapter call happens without an open SQLite
        transaction.
        """

        if not isinstance(event, OutboxEvent):
            raise TypeError("event must be an OutboxEvent")

        current = self._load_claim(event)
        if current is None:
            return "lease_lost"

        try:
            memory = self._load_latest_memory(current)
        except Exception as exc:
            # A transient DB read failure should not lose the event, while a
            # corrupt/owner-mismatched event is a permanent failure.
            permanent = isinstance(exc, PermanentSyncError)
            return self._mark_failed(current, exc, permanent=permanent)

        try:
            self._sync_current_state(current, memory)
        except PermanentSyncError as exc:
            return self._mark_failed(current, exc, permanent=True)
        except Exception as exc:
            permanent = (
                isinstance(exc, VectorSyncError)
                and not exc.retryable
            )
            return self._mark_failed(current, exc, permanent=permanent)

        if self._mark_completed(current):
            return "completed"
        return "lease_lost"

    # ------------------------------------------------------------------
    # Batch execution / graceful stop
    # ------------------------------------------------------------------
    def release_claimed_event(
        self,
        event: OutboxEvent,
        reason: str = "worker stopped before processing",
    ) -> bool:
        """Return an unprocessed claimed event to the queue without consuming
        an attempt."""

        now_text = self._now_text()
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
                (now_text, safe_reason, event.event_id, event.claim_token),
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

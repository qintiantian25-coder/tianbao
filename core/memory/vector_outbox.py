"""Durable event definitions for future vector-index synchronisation.

SQLite remains the authoritative memory store.  This module knows how to
describe work for a vector index, but it intentionally has no Qdrant or
embedding dependency.  ``MemoryStore`` writes events in the same transaction
as the memory mutation, and ``outbox_worker`` processes them later.

Event payloads never contain memory content.  A worker reads the latest
authoritative row from SQLite before calling the index adapter, so out-of-order
or old events cannot overwrite a newer index state.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Optional, Protocol, runtime_checkable

OUTBOX_OPERATION_UPSERT = "upsert"
OUTBOX_OPERATION_UPDATE_PAYLOAD = "update_payload"
OUTBOX_OPERATION_DELETE = "delete"

OUTBOX_OPERATIONS = frozenset({
    OUTBOX_OPERATION_UPSERT,
    OUTBOX_OPERATION_UPDATE_PAYLOAD,
    OUTBOX_OPERATION_DELETE,
})

OUTBOX_STATUS_PENDING = "pending"
OUTBOX_STATUS_PROCESSING = "processing"
OUTBOX_STATUS_COMPLETED = "completed"
OUTBOX_STATUS_FAILED = "failed"

OUTBOX_STATUSES = frozenset({
    OUTBOX_STATUS_PENDING,
    OUTBOX_STATUS_PROCESSING,
    OUTBOX_STATUS_COMPLETED,
    OUTBOX_STATUS_FAILED,
})

SYNC_STATE_PRESENT = "present"
SYNC_STATE_ABSENT = "absent"
SYNC_STATES = frozenset({SYNC_STATE_PRESENT, SYNC_STATE_ABSENT})

# Fields that can affect retrieval filtering or ranking without changing the
# embedding text.  Reinforcements are intentionally absent: current strength is
# time-dependent and should be read from SQLite at ranking time.
RETRIEVAL_PAYLOAD_FIELDS = (
    "type",
    "scope",
    "status",
    "importance",
    "confirmed_core",
)


class OutboxError(Exception):
    """Base class for outbox infrastructure failures."""


class OutboxValidationError(OutboxError, ValueError):
    """An event or worker argument is invalid."""


class VectorSyncError(Exception):
    """Adapter-defined sync error.

    ``safe_message`` must never contain private memory content.  The worker
    stores only this explicitly safe text.  Unknown exception messages are
    reduced to their class name.
    """

    retryable = True

    def __init__(self, safe_message: str = "") -> None:
        self.safe_message = str(safe_message)[:200]
        super().__init__(self.safe_message)


class RetryableSyncError(VectorSyncError):
    """A transient failure that should be retried with backoff."""

    retryable = True


class PermanentSyncError(VectorSyncError):
    """A failure that will not be fixed by retrying."""

    retryable = False


class VectorPointMissingError(VectorSyncError):
    """Optional adapter signal that ``update_payload`` found no point.

    The worker treats this as a cue to perform a full ``upsert`` instead of
    silently completing an update that changed no vector.
    """

    retryable = False


@runtime_checkable
class VectorIndexAdapter(Protocol):
    """Minimal replaceable interface for a future Qdrant adapter.

    Implementations must be idempotent for the same final memory state.
    """

    def upsert(self, memory: Mapping[str, Any]) -> None:
        ...

    def update_payload(self, memory: Mapping[str, Any]) -> None:
        ...

    def delete(self, memory_id: int) -> None:
        ...


@dataclass(frozen=True)
class OutboxEvent:
    event_id: int
    memory_id: int
    owner_id: str
    operation: str
    content_version: int
    created_at: str
    processed_at: Optional[str]
    attempts: int
    next_retry_at: str
    last_error: Optional[str]
    status: str
    claimed_at: Optional[str]
    claimed_by: Optional[str]
    claim_token: Optional[str]
    lease_expires_at: Optional[str]

    @classmethod
    def from_row(cls, row: Any) -> "OutboxEvent":
        data = dict(row)
        return cls(
            event_id=int(data["event_id"]),
            memory_id=int(data["memory_id"]),
            owner_id=data["owner_id"],
            operation=data["operation"],
            content_version=int(data["content_version"]),
            created_at=data["created_at"],
            processed_at=data["processed_at"],
            attempts=int(data["attempts"]),
            next_retry_at=data["next_retry_at"],
            last_error=data["last_error"],
            status=data["status"],
            claimed_at=data["claimed_at"],
            claimed_by=data["claimed_by"],
            claim_token=data["claim_token"],
            lease_expires_at=data["lease_expires_at"],
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "memory_id": self.memory_id,
            "owner_id": self.owner_id,
            "operation": self.operation,
            "content_version": self.content_version,
            "created_at": self.created_at,
            "processed_at": self.processed_at,
            "attempts": self.attempts,
            "next_retry_at": self.next_retry_at,
            "last_error": self.last_error,
            "status": self.status,
            "claimed_at": self.claimed_at,
            "claimed_by": self.claimed_by,
            "claim_token": self.claim_token,
            "lease_expires_at": self.lease_expires_at,
        }


def normalize_utc_datetime(value: Any, field_name: str = "time") -> datetime:
    """Return an aware UTC datetime, rejecting naive/ambiguous values."""

    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise OutboxValidationError(
                f"{field_name} must be an ISO-8601 timestamp"
            ) from exc
    else:
        raise OutboxValidationError(
            f"{field_name} must be a timezone-aware datetime or ISO-8601 string"
        )

    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise OutboxValidationError(f"{field_name} must include a timezone")
    return parsed.astimezone(timezone.utc)


def format_utc_datetime(value: Any, field_name: str = "time") -> str:
    return normalize_utc_datetime(value, field_name).isoformat(
        timespec="microseconds"
    )


def utc_now_iso() -> str:
    return format_utc_datetime(datetime.now(timezone.utc), "now")


def plan_memory_event(
    before: Optional[Mapping[str, Any]],
    after: Optional[Mapping[str, Any]],
) -> Optional[str]:
    """Choose the minimal durable event for one memory transition.

    - New memory: ``upsert``.
    - Content change: ``upsert`` so the embedding is rebuilt.
    - Non-archived status/retrieval metadata change: ``update_payload``.
    - Active -> archived: ``delete`` to remove it from the searchable index.
    - Archived -> restored: ``upsert`` to rebuild the index entry.
    - Deleted: ``delete``.
    - Reinforcement-only changes: ``None`` (strength is read live from SQLite).
    - Changes while already archived: ``None`` until the memory is restored.
    """

    if after is None:
        return OUTBOX_OPERATION_DELETE
    if before is None:
        return OUTBOX_OPERATION_UPSERT

    old_status = before.get("status")
    new_status = after.get("status")

    if new_status == "archived":
        if old_status != "archived":
            return OUTBOX_OPERATION_DELETE
        return None

    if old_status == "archived":
        return OUTBOX_OPERATION_UPSERT

    content_changed = (
        before.get("content") != after.get("content")
        or int(before.get("content_version", 1))
        != int(after.get("content_version", 1))
    )
    if content_changed:
        return OUTBOX_OPERATION_UPSERT

    if any(
        before.get(field) != after.get(field)
        for field in RETRIEVAL_PAYLOAD_FIELDS
    ):
        return OUTBOX_OPERATION_UPDATE_PAYLOAD

    return None


def _validate_enqueue_input(
    *,
    memory_id: Any,
    owner_id: Any,
    operation: Any,
    content_version: Any,
) -> None:
    if type(memory_id) is not int or memory_id <= 0:
        raise OutboxValidationError("memory_id must be a positive integer")
    if not isinstance(owner_id, str) or not owner_id.strip():
        raise OutboxValidationError("owner_id must be a non-empty string")
    if operation not in OUTBOX_OPERATIONS:
        raise OutboxValidationError("invalid outbox operation")
    if type(content_version) is not int or content_version < 1:
        raise OutboxValidationError(
            "content_version must be a positive integer"
        )


def enqueue_vector_event(
    conn: Any,
    *,
    memory_id: int,
    owner_id: str,
    operation: str,
    content_version: int,
    created_at: Any = None,
    next_retry_at: Any = None,
) -> int:
    """Insert one pending event using the caller's existing transaction.

    The caller (``MemoryStore``) must already have an open SQLite transaction.
    This function never commits or rolls back by itself.
    """

    _validate_enqueue_input(
        memory_id=memory_id,
        owner_id=owner_id,
        operation=operation,
        content_version=content_version,
    )
    created_text = (
        format_utc_datetime(created_at, "created_at")
        if created_at is not None
        else utc_now_iso()
    )
    retry_text = (
        format_utc_datetime(next_retry_at, "next_retry_at")
        if next_retry_at is not None
        else created_text
    )

    cursor = conn.execute(
        """
        INSERT INTO memory_vector_outbox (
            memory_id, owner_id, operation, content_version,
            created_at, next_retry_at, status, attempts
        ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0)
        """,
        (
            memory_id,
            owner_id,
            operation,
            content_version,
            created_text,
            retry_text,
        ),
    )
    return int(cursor.lastrowid)


# Schema v2 statements.  They are executed by the existing MemoryStore
# migration runner inside a BEGIN IMMEDIATE transaction.  No memory row is
# modified or deleted.  Existing non-archived memories are backfilled with
# pending upsert events so a future index build cannot silently miss them.
OUTBOX_MIGRATION_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS memory_vector_outbox (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        memory_id INTEGER NOT NULL,
        owner_id TEXT NOT NULL
            CHECK (length(owner_id) > 0 AND length(trim(owner_id)) > 0),
        operation TEXT NOT NULL
            CHECK (operation IN ('upsert', 'update_payload', 'delete')),
        content_version INTEGER NOT NULL
            CHECK (content_version >= 1),
        created_at TEXT NOT NULL,
        processed_at TEXT,
        attempts INTEGER NOT NULL DEFAULT 0
            CHECK (attempts >= 0),
        next_retry_at TEXT NOT NULL,
        last_error TEXT,
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending', 'processing', 'completed', 'failed')),
        claimed_at TEXT,
        claimed_by TEXT,
        claim_token TEXT,
        lease_expires_at TEXT,
        CHECK (
            status <> 'processing'
            OR (
                claimed_at IS NOT NULL
                AND claimed_by IS NOT NULL
                AND length(claimed_by) > 0
                AND claim_token IS NOT NULL
                AND lease_expires_at IS NOT NULL
            )
        )
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_outbox_claim
        ON memory_vector_outbox (status, next_retry_at, event_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_outbox_lease
        ON memory_vector_outbox (status, lease_expires_at, event_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_outbox_memory
        ON memory_vector_outbox (memory_id, event_id)
    """,
    """
    INSERT INTO memory_vector_outbox (
        memory_id, owner_id, operation, content_version,
        created_at, next_retry_at, status, attempts
    )
    SELECT
        memory_id,
        owner_id,
        'upsert',
        content_version,
        strftime('%Y-%m-%dT%H:%M:%f000+00:00', 'now'),
        strftime('%Y-%m-%dT%H:%M:%f000+00:00', 'now'),
        'pending',
        0
    FROM memories
    WHERE status <> 'archived'
    """,
)


# Schema v3 adds durable per-memory synchronisation locks and a small index
# state table.  Upgrading from v2 only creates these tables; all memories and
# outbox events are left untouched.
SYNC_CONTROL_MIGRATION_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS memory_vector_sync_locks (
        memory_id INTEGER PRIMARY KEY,
        owner_id TEXT NOT NULL
            CHECK (length(trim(owner_id)) > 0),
        holder_id TEXT NOT NULL
            CHECK (length(trim(holder_id)) > 0),
        holder_token TEXT NOT NULL
            CHECK (length(trim(holder_token)) > 0),
        acquired_at TEXT NOT NULL,
        heartbeat_at TEXT NOT NULL,
        lease_expires_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_sync_locks_lease
        ON memory_vector_sync_locks (lease_expires_at, memory_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_vector_sync_state (
        memory_id INTEGER PRIMARY KEY,
        owner_id TEXT NOT NULL
            CHECK (length(trim(owner_id)) > 0),
        index_state TEXT NOT NULL
            CHECK (index_state IN ('present', 'absent')),
        indexed_content_version INTEGER
            CHECK (indexed_content_version IS NULL OR indexed_content_version >= 1),
        last_event_id INTEGER,
        updated_at TEXT NOT NULL,
        CHECK (
            (index_state = 'present' AND indexed_content_version IS NOT NULL)
            OR (index_state = 'absent' AND indexed_content_version IS NULL)
        )
    )
    """,
)


__all__ = [
    "OUTBOX_MIGRATION_STATEMENTS",
    "OUTBOX_OPERATIONS",
    "OUTBOX_OPERATION_DELETE",
    "OUTBOX_OPERATION_UPDATE_PAYLOAD",
    "OUTBOX_OPERATION_UPSERT",
    "OUTBOX_STATUSES",
    "OUTBOX_STATUS_COMPLETED",
    "OUTBOX_STATUS_FAILED",
    "OUTBOX_STATUS_PENDING",
    "OUTBOX_STATUS_PROCESSING",
    "OutboxError",
    "OutboxEvent",
    "OutboxValidationError",
    "PermanentSyncError",
    "RETRIEVAL_PAYLOAD_FIELDS",
    "RetryableSyncError",
    "SYNC_CONTROL_MIGRATION_STATEMENTS",
    "SYNC_STATES",
    "SYNC_STATE_ABSENT",
    "SYNC_STATE_PRESENT",
    "VectorIndexAdapter",
    "VectorPointMissingError",
    "VectorSyncError",
    "enqueue_vector_event",
    "format_utc_datetime",
    "normalize_utc_datetime",
    "plan_memory_event",
    "utc_now_iso",
]

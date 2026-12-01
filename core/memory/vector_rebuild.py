"""Administrative helpers to rebuild the Qdrant index from SQLite.

The outbox is the durable source of sync work.  A rebuild enqueues final-state
upsert/delete events for every SQLite memory; the normal Worker performs the
actual embedding and Qdrant calls.  No memory content is copied into events.
"""

from __future__ import annotations

from .memory_store import MemoryStore
from .vector_outbox import (
    OUTBOX_OPERATION_DELETE,
    OUTBOX_OPERATION_UPSERT,
    enqueue_vector_event,
    utc_now_iso,
)


def enqueue_rebuild_events(
    store: MemoryStore,
    *,
    include_archived: bool = True,
) -> dict[str, int]:
    """Queue rebuild work for every memory, returning operation counts.

    Existing pending/processing events are left in place.  Duplicate upserts
    are harmless because Adapters are idempotent and Workers always read the
    latest SQLite state.  Archived memories get delete events so a stale index
    is cleaned up as well.
    """

    if not isinstance(store, MemoryStore):
        raise TypeError("store must be a MemoryStore")
    if type(include_archived) is not bool:
        raise TypeError("include_archived must be a boolean")

    now_text = utc_now_iso()
    counts = {"upsert": 0, "delete": 0, "skipped": 0}
    with store._infrastructure_transaction() as conn:
        rows = conn.execute(
            """
            SELECT memory_id, owner_id, status, content_version
            FROM memories
            ORDER BY memory_id
            """
        ).fetchall()
        for row in rows:
            status = row["status"]
            if status == "archived":
                if not include_archived:
                    counts["skipped"] += 1
                    continue
                operation = OUTBOX_OPERATION_DELETE
            else:
                operation = OUTBOX_OPERATION_UPSERT
            enqueue_vector_event(
                conn,
                memory_id=int(row["memory_id"]),
                owner_id=row["owner_id"],
                operation=operation,
                content_version=int(row["content_version"]),
                created_at=now_text,
            )
            counts[operation] += 1
    return counts


__all__ = ["enqueue_rebuild_events"]

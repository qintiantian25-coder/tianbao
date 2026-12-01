#!/usr/bin/env python3
"""Queue a full Qdrant rebuild from the authoritative SQLite memories.

Run this after restoring a lost Qdrant collection, changing the collection
name, or during index repair.  Then run memory_vector_worker.py to consume the
queued upsert/delete events.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from core.memory.memory_store import DEFAULT_DB_PATH, MemoryStore  # noqa: E402
from core.memory.vector_rebuild import enqueue_rebuild_events  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Queue a Qdrant memory rebuild")
    parser.add_argument(
        "--db",
        default=os.environ.get("TIANBAO_MEMORY_DB", str(DEFAULT_DB_PATH)),
    )
    parser.add_argument(
        "--skip-archived-deletes",
        action="store_true",
        help="do not enqueue delete events for archived memories",
    )
    args = parser.parse_args()

    store = MemoryStore(args.db)
    try:
        counts = enqueue_rebuild_events(
            store,
            include_archived=not args.skip_archived_deletes,
        )
    finally:
        store.close()
    print(json.dumps(counts, ensure_ascii=False))
    print("Now run scripts/memory_vector_worker.py to process the queued work.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

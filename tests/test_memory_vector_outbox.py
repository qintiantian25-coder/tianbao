import sqlite3
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.memory import memory_store as memory_store_module
from core.memory.memory_store import (
    SCHEMA_VERSION,
    MemoryConflictError,
    MemoryNotFoundError,
    MemorySchemaError,
    MemoryStore,
    MemoryStoreError,
    MemoryValidationError,
)
from core.memory.outbox_worker import VectorOutboxWorker
from core.memory.vector_outbox import (
    OUTBOX_OPERATION_DELETE,
    OUTBOX_OPERATION_UPDATE_PAYLOAD,
    OUTBOX_OPERATION_UPSERT,
    OUTBOX_STATUS_COMPLETED,
    OUTBOX_STATUS_FAILED,
    OUTBOX_STATUS_PENDING,
    OUTBOX_STATUS_PROCESSING,
    SYNC_STATE_ABSENT,
    SYNC_STATE_PRESENT,
    PermanentSyncError,
    RetryableSyncError,
    VectorPointMissingError,
    format_utc_datetime,
)


class FakeClock:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += timedelta(seconds=seconds)


class FakeVectorAdapter:
    """Thread-safe in-memory stand-in for a future Qdrant adapter."""

    def __init__(self):
        self.calls = []
        self.state = {}
        self.errors = []
        self.on_call = None
        self._lock = threading.Lock()

    def _invoke(self, operation, memory_id, memory=None):
        with self._lock:
            self.calls.append({
                "operation": operation,
                "memory_id": memory_id,
                "memory": dict(memory) if memory is not None else None,
            })
            error = self.errors.pop(0) if self.errors else None
        if error is not None:
            raise error
        if self.on_call is not None:
            self.on_call(operation, memory_id)
        with self._lock:
            if operation == "upsert":
                self.state[memory_id] = dict(memory)
            elif operation == "update_payload":
                if memory_id in self.state:
                    self.state[memory_id].update(memory)
                else:
                    self.state[memory_id] = dict(memory)
            elif operation == "delete":
                self.state.pop(memory_id, None)
            else:
                raise AssertionError(f"unexpected adapter operation: {operation}")

    def upsert(self, memory):
        self._invoke("upsert", memory["memory_id"], memory)

    def update_payload(self, memory):
        self._invoke("update_payload", memory["memory_id"], memory)

    def delete(self, memory_id):
        self._invoke("delete", memory_id)

    def count(self, operation=None):
        with self._lock:
            if operation is None:
                return len(self.calls)
            return sum(call["operation"] == operation for call in self.calls)

    def last_call(self):
        with self._lock:
            return dict(self.calls[-1]) if self.calls else None


class BlockingFirstUpsertAdapter(FakeVectorAdapter):
    """Blocks before the first upsert's external write is applied."""

    def __init__(self):
        super().__init__()
        self.upsert_started = threading.Event()
        self.release_upsert = threading.Event()
        self._block_lock = threading.Lock()
        self._block_next = True

    def upsert(self, memory):
        with self._block_lock:
            should_block = self._block_next
            self._block_next = False
        if should_block:
            self.upsert_started.set()
            if not self.release_upsert.wait(timeout=5):
                raise RuntimeError("blocked adapter was not released")
        super().upsert(memory)


class BarrierUpsertAdapter(FakeVectorAdapter):
    """Requires two different-memory upserts to be in flight together."""

    def __init__(self, parties=2):
        super().__init__()
        self.barrier = threading.Barrier(parties)

    def upsert(self, memory):
        self.barrier.wait(timeout=5)
        super().upsert(memory)


class MemoryVectorOutboxTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.db_path = Path(self.temp_dir.name) / "memory.db"
        self.store = MemoryStore(self.db_path)
        self.addCleanup(self.store.close)
        self.owner_id = "owner-a"
        self.other_owner_id = "owner-b"
        self._source_counter = 0
        self.clock = FakeClock(
            datetime.now(timezone.utc) + timedelta(seconds=10)
        )
        self.adapter = FakeVectorAdapter()
        self.worker = self.make_worker("worker-a", self.adapter)

    def make_worker(
        self,
        worker_id,
        adapter,
        *,
        store=None,
        **overrides,
    ):
        options = {
            "worker_id": worker_id,
            "batch_size": 10,
            "lease_seconds": 60,
            "max_attempts": 3,
            "retry_base_seconds": 5,
            "retry_max_seconds": 60,
            "now_fn": self.clock,
        }
        options.update(overrides)
        return VectorOutboxWorker(store or self.store, adapter, **options)

    def new_store(self):
        store = MemoryStore(self.db_path)
        self.addCleanup(store.close)
        return store

    def next_source(self):
        self._source_counter += 1
        return f"chat_{self._source_counter:04d}"

    def add_memory(self, **overrides):
        fields = {
            "owner_id": self.owner_id,
            "type": "preference",
            "content": "主人喜欢草莓蛋糕",
            "source_message_id": self.next_source(),
            "importance": 0.7,
        }
        fields.update(overrides)
        return self.store.add_memory(**fields)

    def fetch_events(self, *, memory_id=None, status=None, db_path=None):
        clauses = []
        parameters = []
        if memory_id is not None:
            clauses.append("memory_id = ?")
            parameters.append(memory_id)
        if status is not None:
            clauses.append("status = ?")
            parameters.append(status)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with sqlite3.connect(db_path or self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM memory_vector_outbox"
                + where
                + " ORDER BY event_id",
                tuple(parameters),
            ).fetchall()
        return [dict(row) for row in rows]

    def fetch_one_event(self, event_id):
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM memory_vector_outbox WHERE event_id = ?",
                (event_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def count_rows(self, table):
        with sqlite3.connect(self.db_path) as conn:
            return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def fetch_sync_state(self, memory_id):
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM memory_vector_sync_state WHERE memory_id = ?",
                (memory_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def fetch_memory_lock(self, memory_id):
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM memory_vector_sync_locks WHERE memory_id = ?",
                (memory_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def wait_for(self, event, timeout=2):
        self.assertTrue(event.wait(timeout), "timed out waiting for test event")

    def start_worker(self, worker, result, errors, limit=None):
        thread = threading.Thread(
            target=lambda: self._capture_worker(
                worker, result, errors, limit
            ),
            daemon=True,
        )
        thread.start()
        return thread

    def start_claimed_event(self, worker, event, result, errors):
        def target():
            try:
                result["outcome"] = worker.process_claimed_event(event)
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        return thread

    @staticmethod
    def _capture_worker(worker, result, errors, limit=None):
        try:
            result.update(worker.run_once(limit=limit).as_dict())
        except BaseException as exc:
            errors.append(exc)

    # 1. schema v1 -> latest, no data loss, historical active memories backfilled
    def test_01_schema_v1_upgrades_to_latest_and_backfills(self):
        v1_path = Path(self.temp_dir.name) / "legacy_v1.db"
        with patch.object(memory_store_module, "SCHEMA_VERSION", 1):
            legacy = MemoryStore(v1_path)
            legacy.close()

        timestamp = "2026-11-01T00:00:00.000000+00:00"
        with sqlite3.connect(v1_path) as conn:
            self.assertEqual(
                conn.execute("PRAGMA user_version").fetchone()[0], 1
            )
            self.assertIsNone(
                conn.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type='table' AND name='memory_vector_outbox'"
                ).fetchone()
            )
            conn.execute(
                """
                INSERT INTO memories (
                    owner_id, type, content, scope, status, importance,
                    confirmed_core, reinforcement_count,
                    strength_at_last_reinforcement, created_at, updated_at,
                    last_reinforced_at, source_message_id, content_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self.owner_id,
                    "preference",
                    "历史有效记忆",
                    "private",
                    "active",
                    0.7,
                    0,
                    0,
                    0.7,
                    timestamp,
                    timestamp,
                    timestamp,
                    "legacy_active",
                    1,
                ),
            )
            conn.execute(
                """
                INSERT INTO memories (
                    owner_id, type, content, scope, status, importance,
                    confirmed_core, reinforcement_count,
                    strength_at_last_reinforcement, created_at, updated_at,
                    last_reinforced_at, source_message_id, content_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self.owner_id,
                    "event",
                    "历史归档记忆",
                    "private",
                    "archived",
                    0.4,
                    0,
                    0,
                    0.4,
                    timestamp,
                    timestamp,
                    timestamp,
                    "legacy_archived",
                    1,
                ),
            )

        migrated = MemoryStore(v1_path)
        self.addCleanup(migrated.close)

        with sqlite3.connect(v1_path) as conn:
            self.assertEqual(
                conn.execute("PRAGMA user_version").fetchone()[0],
                SCHEMA_VERSION,
            )
            statuses = {
                row[0]
                for row in conn.execute(
                    "SELECT status FROM memories ORDER BY memory_id"
                ).fetchall()
            }
            contents = {
                row[0]
                for row in conn.execute(
                    "SELECT content FROM memories"
                ).fetchall()
            }
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            self.assertEqual(statuses, {"active", "archived"})
            self.assertEqual(contents, {"历史有效记忆", "历史归档记忆"})
            self.assertIn("memory_vector_sync_locks", tables)
            self.assertIn("memory_vector_sync_state", tables)
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM memory_vector_sync_locks"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM memory_vector_sync_state"
                ).fetchone()[0],
                0,
            )

        events = self.fetch_events(db_path=v1_path)
        self.assertEqual(len(events), 1)
        event = events[0]
        active_memory = migrated.list_memories(
            self.owner_id, status="active"
        )[0]
        self.assertEqual(event["memory_id"], active_memory["memory_id"])
        self.assertEqual(event["owner_id"], self.owner_id)
        self.assertEqual(event["operation"], OUTBOX_OPERATION_UPSERT)
        self.assertEqual(event["content_version"], 1)
        self.assertEqual(event["status"], OUTBOX_STATUS_PENDING)
        self.assertIsNone(event["processed_at"])
        self.assertIsNotNone(datetime.fromisoformat(event["created_at"]).tzinfo)
        self.assertIsNotNone(
            datetime.fromisoformat(event["next_retry_at"]).tzinfo
        )

    # 2. new DB initializes directly to the latest schema; future schema is rejected
    def test_02_new_database_is_latest_and_future_version_rejected(self):
        with sqlite3.connect(self.db_path) as conn:
            self.assertEqual(
                conn.execute("PRAGMA user_version").fetchone()[0],
                SCHEMA_VERSION,
            )
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            columns = {
                row[1]
                for row in conn.execute(
                    "PRAGMA table_info(memory_vector_outbox)"
                ).fetchall()
            }
        self.assertIn("memory_vector_outbox", tables)
        self.assertIn("memory_vector_sync_locks", tables)
        self.assertIn("memory_vector_sync_state", tables)
        self.assertNotIn("content", columns)
        self.assertEqual(self.fetch_events(), [])
        self.assertEqual(self.count_rows("memory_vector_sync_locks"), 0)
        self.assertEqual(self.count_rows("memory_vector_sync_state"), 0)

        future_path = Path(self.temp_dir.name) / "future.db"
        with sqlite3.connect(future_path) as conn:
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        with self.assertRaises(MemorySchemaError):
            MemoryStore(future_path)

    def test_02b_latest_schema_missing_required_table_is_rejected(self):
        malformed_path = Path(self.temp_dir.name) / "malformed_latest.db"
        with sqlite3.connect(malformed_path) as conn:
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        with self.assertRaises(MemorySchemaError):
            MemoryStore(malformed_path)

    def test_02c_v2_upgrades_to_v3_without_losing_memory_or_events(self):
        v2_path = Path(self.temp_dir.name) / "legacy_v2.db"
        with patch.object(memory_store_module, "SCHEMA_VERSION", 2):
            legacy = MemoryStore(v2_path)
            memory = legacy.add_memory(
                owner_id=self.owner_id,
                type="preference",
                content="v2 中已有的记忆",
                source_message_id="legacy_v2_source",
                importance=0.7,
            )
            legacy.close()

        with sqlite3.connect(v2_path) as conn:
            self.assertEqual(
                conn.execute("PRAGMA user_version").fetchone()[0], 2
            )
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            self.assertNotIn("memory_vector_sync_locks", tables)
            self.assertNotIn("memory_vector_sync_state", tables)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0], 1
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM memory_vector_outbox"
                ).fetchone()[0],
                1,
            )

        upgraded = MemoryStore(v2_path)
        self.addCleanup(upgraded.close)
        with sqlite3.connect(v2_path) as conn:
            self.assertEqual(
                conn.execute("PRAGMA user_version").fetchone()[0],
                SCHEMA_VERSION,
            )
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            self.assertIn("memory_vector_sync_locks", tables)
            self.assertIn("memory_vector_sync_state", tables)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0], 1
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM memory_vector_outbox"
                ).fetchone()[0],
                1,
            )

        loaded = upgraded.get_memory(memory["memory_id"], self.owner_id)
        self.assertEqual(loaded["content"], "v2 中已有的记忆")
        events = self.fetch_events(db_path=v2_path)
        self.assertEqual(events[0]["status"], OUTBOX_STATUS_PENDING)
        self.assertEqual(events[0]["operation"], OUTBOX_OPERATION_UPSERT)

    # 3. insert and event are both committed
    def test_03_add_memory_writes_atomic_upsert_event(self):
        memory = self.add_memory()

        self.assertEqual(self.count_rows("memories"), 1)
        events = self.fetch_events(memory_id=memory["memory_id"])
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["owner_id"], self.owner_id)
        self.assertEqual(event["operation"], OUTBOX_OPERATION_UPSERT)
        self.assertEqual(event["content_version"], 1)
        self.assertEqual(event["status"], OUTBOX_STATUS_PENDING)
        self.assertEqual(event["attempts"], 0)
        self.assertEqual(event["created_at"], memory["updated_at"])
        self.assertEqual(event["next_retry_at"], memory["updated_at"])
        self.assertIsNone(event["claimed_at"])
        self.assertIsNone(event["claimed_by"])
        self.assertIsNone(event["claim_token"])
        self.assertIsNone(event["lease_expires_at"])
        self.assertEqual(self.adapter.calls, [])

    # 4. outbox failure rolls back the memory insert
    def test_04_outbox_failure_leaves_no_memory_or_orphan_event(self):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TRIGGER force_outbox_insert_failure
                BEFORE INSERT ON memory_vector_outbox
                BEGIN
                    SELECT RAISE(ABORT, 'forced outbox failure');
                END
                """
            )

        with self.assertRaises(MemoryStoreError):
            self.add_memory()

        self.assertEqual(self.count_rows("memories"), 0)
        self.assertEqual(self.count_rows("memory_vector_outbox"), 0)

        with sqlite3.connect(self.db_path) as conn:
            conn.execute("DROP TRIGGER force_outbox_insert_failure")
        memory = self.add_memory()
        self.assertEqual(self.count_rows("memories"), 1)
        self.assertEqual(
            len(self.fetch_events(memory_id=memory["memory_id"])), 1
        )

    def test_04b_memory_insert_failure_leaves_no_orphan_event(self):
        memory = self.add_memory(
            source_message_id="duplicate_source",
            content="唯一内容",
        )
        self.assertEqual(self.count_rows("memories"), 1)
        self.assertEqual(
            self.count_rows("memory_vector_outbox"), 1
        )

        with self.assertRaises(MemoryConflictError):
            self.add_memory(
                source_message_id="duplicate_source",
                content="唯一内容",
            )
        self.assertEqual(self.count_rows("memories"), 1)
        self.assertEqual(
            self.count_rows("memory_vector_outbox"), 1
        )
        self.assertEqual(
            len(self.fetch_events(memory_id=memory["memory_id"])), 1
        )

    # 5. content changes produce upsert events and increment version
    def test_05_content_update_produces_upsert_with_new_version(self):
        memory = self.add_memory(content="旧内容")
        updated = self.store.update_memory(
            memory["memory_id"],
            self.owner_id,
            content="新内容",
        )

        events = self.fetch_events(memory_id=memory["memory_id"])
        self.assertEqual(
            [event["operation"] for event in events],
            [OUTBOX_OPERATION_UPSERT, OUTBOX_OPERATION_UPSERT],
        )
        self.assertEqual(
            [event["content_version"] for event in events], [1, 2]
        )
        self.assertEqual(updated["content_version"], 2)
        self.assertEqual(
            events[-1]["created_at"], updated["updated_at"]
        )

    # 6. metadata changes produce update_payload, not embedding work
    def test_06_metadata_update_produces_update_payload(self):
        memory = self.add_memory()
        updated = self.store.update_memory(
            memory["memory_id"],
            self.owner_id,
            status="active",
            scope="shared",
            importance=0.8,
            confirmed_core=True,
        )

        events = self.fetch_events(memory_id=memory["memory_id"])
        self.assertEqual(
            [event["operation"] for event in events],
            [OUTBOX_OPERATION_UPSERT, OUTBOX_OPERATION_UPDATE_PAYLOAD],
        )
        self.assertEqual(events[-1]["content_version"], 1)
        self.assertEqual(updated["content_version"], 1)

        # Non-retrieval-only fields do not create extra low-value events.
        self.store.update_memory(
            memory["memory_id"],
            self.owner_id,
            source_message_id="renamed_source",
        )
        self.assertEqual(
            len(self.fetch_events(memory_id=memory["memory_id"])), 2
        )

    def test_06b_metadata_worker_calls_update_payload(self):
        memory = self.add_memory()
        self.worker.run_once()
        self.assertEqual(self.adapter.count("upsert"), 1)

        self.store.update_memory(
            memory["memory_id"], self.owner_id, status="active"
        )
        result = self.worker.run_once()

        self.assertEqual(result.completed, 1)
        self.assertEqual(self.adapter.count("upsert"), 1)
        self.assertEqual(self.adapter.count("update_payload"), 1)
        self.assertEqual(
            self.adapter.state[memory["memory_id"]]["status"], "active"
        )

    # 7. reinforcement does not enqueue low-value events
    def test_07_reinforcement_does_not_enqueue_sync_event(self):
        memory = self.add_memory()
        events_before = self.fetch_events(memory_id=memory["memory_id"])
        self.assertEqual(len(events_before), 1)

        reinforced = self.store.reinforce_memory(
            memory["memory_id"],
            self.owner_id,
            current_time=self.clock.value,
        )
        self.assertGreater(reinforced["reinforcement_count"], 0)
        self.assertEqual(
            len(self.fetch_events(memory_id=memory["memory_id"])), 1
        )

        self.store.update_memory(
            memory["memory_id"],
            self.owner_id,
            reinforcement_count=5,
            strength_at_last_reinforcement=0.5,
            last_reinforced_at=self.clock.value,
        )
        self.assertEqual(
            len(self.fetch_events(memory_id=memory["memory_id"])), 1
        )

    # 8. archive removes the vector and preserves the memory row
    def test_08_archive_produces_delete_and_worker_removes_vector(self):
        memory = self.add_memory()
        self.worker.run_once()
        self.assertIn(memory["memory_id"], self.adapter.state)

        archived = self.store.archive_memory(
            memory["memory_id"], self.owner_id
        )
        self.assertEqual(archived["status"], "archived")

        events = self.fetch_events(memory_id=memory["memory_id"])
        self.assertEqual(events[-1]["operation"], OUTBOX_OPERATION_DELETE)
        self.assertEqual(events[-1]["content_version"], 1)

        result = self.worker.run_once()
        self.assertEqual(result.completed, 1)
        self.assertNotIn(memory["memory_id"], self.adapter.state)
        self.assertEqual(
            self.store.get_memory(
                memory["memory_id"], self.owner_id
            )["status"],
            "archived",
        )
        sync_state = self.fetch_sync_state(memory["memory_id"])
        self.assertEqual(sync_state["index_state"], SYNC_STATE_ABSENT)
        self.assertEqual(sync_state["owner_id"], self.owner_id)

    # 9. hard deletion keeps a usable delete event
    def test_09_hard_delete_keeps_delete_event_and_worker_deletes(self):
        memory = self.add_memory()
        self.worker.run_once()
        self.assertIn(memory["memory_id"], self.adapter.state)

        self.assertTrue(
            self.store.delete_memory(memory["memory_id"], self.owner_id)
        )
        self.assertEqual(self.count_rows("memories"), 0)

        events = self.fetch_events(memory_id=memory["memory_id"])
        delete_event = events[-1]
        self.assertEqual(delete_event["operation"], OUTBOX_OPERATION_DELETE)
        self.assertEqual(delete_event["owner_id"], self.owner_id)
        self.assertEqual(delete_event["content_version"], 1)
        self.assertEqual(delete_event["status"], OUTBOX_STATUS_PENDING)

        result = self.worker.run_once()
        self.assertEqual(result.completed, 1)
        self.assertNotIn(memory["memory_id"], self.adapter.state)
        self.assertEqual(
            self.fetch_one_event(delete_event["event_id"])["status"],
            OUTBOX_STATUS_COMPLETED,
        )
        sync_state = self.fetch_sync_state(memory["memory_id"])
        self.assertEqual(sync_state["index_state"], SYNC_STATE_ABSENT)
        self.assertEqual(sync_state["owner_id"], self.owner_id)

    # 10. pending event survives close/reopen
    def test_10_pending_event_survives_reconnect(self):
        memory = self.add_memory()
        event = self.fetch_events(memory_id=memory["memory_id"])[0]
        self.store.close()

        reopened = MemoryStore(self.db_path)
        self.addCleanup(reopened.close)
        rows = self.fetch_events(memory_id=memory["memory_id"])
        self.assertEqual(rows[0]["event_id"], event["event_id"])
        self.assertEqual(rows[0]["status"], OUTBOX_STATUS_PENDING)

        worker = VectorOutboxWorker(
            reopened,
            self.adapter,
            worker_id="worker-reopened",
            now_fn=self.clock,
            lease_seconds=60,
            max_attempts=3,
            retry_base_seconds=5,
            retry_max_seconds=60,
        )
        result = worker.run_once()
        self.assertEqual(result.completed, 1)
        self.assertIn(memory["memory_id"], self.adapter.state)

    # 11. success is recorded only after the adapter call
    def test_11_success_marks_event_completed_and_no_tx_during_adapter(self):
        memory = self.add_memory()
        transaction_states = []

        def probe(operation, memory_id):
            transaction_states.append(self.store._conn.in_transaction)

        self.adapter.on_call = probe
        result = self.worker.run_once()

        self.assertEqual(result.claimed, 1)
        self.assertEqual(result.completed, 1)
        event = self.fetch_events(memory_id=memory["memory_id"])[0]
        self.assertEqual(event["status"], OUTBOX_STATUS_COMPLETED)
        self.assertIsNotNone(event["processed_at"])
        self.assertEqual(event["attempts"], 1)
        self.assertIsNone(event["last_error"])
        self.assertIsNone(event["claimed_at"])
        self.assertIsNone(event["claimed_by"])
        self.assertIsNone(event["claim_token"])
        self.assertEqual(transaction_states, [False])
        self.assertEqual(
            self.adapter.state[memory["memory_id"]]["content"],
            memory["content"],
        )

    # 12. retryable failure retries with backoff and then succeeds
    def test_12_retryable_failure_retries_then_succeeds(self):
        memory = self.add_memory()
        self.adapter.errors = [RetryableSyncError("temporary")]

        first = self.worker.run_once()
        self.assertEqual(first.retried, 1)
        event = self.fetch_one_event(
            self.fetch_events(memory_id=memory["memory_id"])[0]["event_id"]
        )
        self.assertEqual(event["status"], OUTBOX_STATUS_PENDING)
        self.assertEqual(event["attempts"], 1)
        self.assertEqual(event["last_error"], "RetryableSyncError: temporary")
        self.assertGreater(
            datetime.fromisoformat(event["next_retry_at"]),
            self.clock.value,
        )
        self.assertIsNone(event["claim_token"])

        no_work = self.worker.run_once()
        self.assertEqual(no_work.claimed, 0)

        self.clock.advance(6)
        second = self.worker.run_once()
        self.assertEqual(second.completed, 1)
        event = self.fetch_one_event(event["event_id"])
        self.assertEqual(event["status"], OUTBOX_STATUS_COMPLETED)
        self.assertEqual(event["attempts"], 2)
        self.assertIn(memory["memory_id"], self.adapter.state)

    # 13. expired lease is recovered by another worker
    def test_13_expired_lease_is_recovered_without_duplicate_processing(self):
        memory = self.add_memory()
        first_claim = self.worker.claim_batch(limit=1)
        self.assertEqual(len(first_claim), 1)
        old_event = first_claim[0]

        second_adapter = FakeVectorAdapter()
        second_worker = self.make_worker(
            "worker-b", second_adapter, lease_seconds=60
        )
        self.assertEqual(second_worker.claim_batch(limit=1), [])

        self.clock.advance(61)
        second_claim = second_worker.claim_batch(limit=1)
        self.assertEqual(len(second_claim), 1)
        recovered = second_claim[0]
        self.assertEqual(recovered.event_id, old_event.event_id)
        self.assertEqual(recovered.attempts, 2)
        self.assertEqual(recovered.claimed_by, "worker-b")
        self.assertNotEqual(recovered.claim_token, old_event.claim_token)

        self.assertEqual(
            self.worker.process_claimed_event(old_event), "lease_lost"
        )
        self.assertEqual(second_adapter.calls, [])

        self.assertEqual(
            second_worker.process_claimed_event(recovered), "completed"
        )
        event = self.fetch_one_event(recovered.event_id)
        self.assertEqual(event["status"], OUTBOX_STATUS_COMPLETED)
        self.assertEqual(event["attempts"], 2)
        self.assertIn(memory["memory_id"], second_adapter.state)

    # 14. concurrent workers never claim the same event
    def test_14_concurrent_workers_do_not_claim_same_event(self):
        memories = [
            self.add_memory(content=f"并发记忆 {index}")
            for index in range(20)
        ]
        expected = {
            event["event_id"] for event in self.fetch_events()
        }
        self.assertEqual(len(expected), 20)

        store_a = MemoryStore(self.db_path)
        store_b = MemoryStore(self.db_path)
        self.addCleanup(store_a.close)
        self.addCleanup(store_b.close)
        worker_a = VectorOutboxWorker(
            store_a,
            FakeVectorAdapter(),
            worker_id="concurrent-a",
            batch_size=5,
            now_fn=self.clock,
            lease_seconds=60,
            max_attempts=3,
        )
        worker_b = VectorOutboxWorker(
            store_b,
            FakeVectorAdapter(),
            worker_id="concurrent-b",
            batch_size=5,
            now_fn=self.clock,
            lease_seconds=60,
            max_attempts=3,
        )

        def drain(worker):
            claimed = []
            while True:
                batch = worker.claim_batch(limit=5)
                if not batch:
                    break
                claimed.extend(event.event_id for event in batch)
            return claimed

        with ThreadPoolExecutor(max_workers=2) as executor:
            claimed_a = executor.submit(drain, worker_a).result()
            claimed_b = executor.submit(drain, worker_b).result()

        all_claimed = claimed_a + claimed_b
        self.assertEqual(len(all_claimed), len(set(all_claimed)))
        self.assertEqual(set(all_claimed), expected)
        self.assertEqual(
            len(self.fetch_events(status=OUTBOX_STATUS_PROCESSING)), 20
        )
        self.assertEqual(len(memories), 20)

    # 15. re-processing an already completed event is harmless
    def test_15_reprocessing_completed_event_is_idempotent(self):
        self.add_memory()
        claimed = self.worker.claim_batch(limit=1)
        event = claimed[0]
        self.assertEqual(
            self.worker.process_claimed_event(event), "completed"
        )
        calls_after_success = self.adapter.count()

        self.assertEqual(
            self.worker.process_claimed_event(event), "lease_lost"
        )
        self.assertEqual(self.adapter.count(), calls_after_success)
        self.assertEqual(
            self.fetch_one_event(event.event_id)["status"],
            OUTBOX_STATUS_COMPLETED,
        )

    # 16. old events cannot overwrite newer content or resurrect deletes
    def test_16_old_upsert_event_uses_latest_content(self):
        memory = self.add_memory(content="版本一")
        self.store.update_memory(
            memory["memory_id"], self.owner_id, content="版本二"
        )
        self.store.update_memory(
            memory["memory_id"], self.owner_id, content="版本三"
        )
        claimed = self.worker.claim_batch(limit=10)
        self.assertEqual(len(claimed), 3)

        oldest = claimed[0]
        self.assertEqual(
            self.worker.process_claimed_event(oldest), "completed"
        )
        self.assertEqual(
            self.adapter.state[memory["memory_id"]]["content"], "版本三"
        )
        for event in claimed[1:]:
            self.assertEqual(
                self.worker.process_claimed_event(event), "completed"
            )
        self.assertEqual(
            self.adapter.state[memory["memory_id"]]["content"], "版本三"
        )
        self.assertEqual(self.adapter.count("upsert"), 3)
        self.assertEqual(self.adapter.count("delete"), 0)

    def test_16b_stale_delete_does_not_remove_restored_memory(self):
        memory = self.add_memory()
        self.store.archive_memory(memory["memory_id"], self.owner_id)
        self.store.update_memory(
            memory["memory_id"], self.owner_id, status="active"
        )

        claimed = self.worker.claim_batch(limit=10)
        self.assertEqual(len(claimed), 3)
        self.assertEqual(
            [event.operation for event in claimed],
            [
                OUTBOX_OPERATION_UPSERT,
                OUTBOX_OPERATION_DELETE,
                OUTBOX_OPERATION_UPSERT,
            ],
        )
        delete_event = next(
            event
            for event in claimed
            if event.operation == OUTBOX_OPERATION_DELETE
        )

        self.assertEqual(
            self.worker.process_claimed_event(delete_event), "completed"
        )
        self.assertEqual(self.adapter.last_call()["operation"], "upsert")
        self.assertEqual(
            self.adapter.state[memory["memory_id"]]["status"], "active"
        )
        for event in claimed:
            if event is not delete_event:
                self.assertEqual(
                    self.worker.process_claimed_event(event), "completed"
                )
        self.assertEqual(self.adapter.count("delete"), 0)

    # 17. owner isolation, including a forged outbox owner
    def test_17_owner_isolation_and_forged_event_cannot_delete_vector(self):
        memory = self.add_memory()
        self.worker.run_once()
        self.assertIn(memory["memory_id"], self.adapter.state)
        calls_before = self.adapter.count()

        with self.assertRaises(MemoryNotFoundError):
            self.store.get_memory(memory["memory_id"], self.other_owner_id)
        with self.assertRaises(MemoryNotFoundError):
            self.store.update_memory(
                memory["memory_id"], self.other_owner_id, content="越权"
            )
        self.assertFalse(
            self.store.delete_memory(
                memory["memory_id"], self.other_owner_id
            )
        )

        now_text = format_utc_datetime(self.clock.value)
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO memory_vector_outbox (
                    memory_id, owner_id, operation, content_version,
                    created_at, next_retry_at, status, attempts
                ) VALUES (?, ?, 'delete', 1, ?, ?, 'pending', 0)
                """,
                (
                    memory["memory_id"],
                    self.other_owner_id,
                    now_text,
                    now_text,
                ),
            )

        result = self.worker.run_once()
        self.assertEqual(result.failed, 1)
        self.assertEqual(self.adapter.count(), calls_before)
        self.assertIn(memory["memory_id"], self.adapter.state)
        forged = self.fetch_events(
            memory_id=memory["memory_id"], status=OUTBOX_STATUS_FAILED
        )[0]
        self.assertEqual(
            forged["last_error"],
            "PermanentSyncError: event owner does not own memory",
        )

    # 18. SQL injection and invalid input cannot bypass access controls
    def test_18_sql_injection_and_invalid_input_are_contained(self):
        memory = self.add_memory()
        injection_owner = "owner-b' OR '1'='1"

        with self.assertRaises(MemoryNotFoundError):
            self.store.get_memory(memory["memory_id"], injection_owner)
        self.assertEqual(
            self.store.list_memories(injection_owner), []
        )

        payload = "'); DROP TABLE memory_vector_outbox; --"
        injected = self.add_memory(content=payload)
        with sqlite3.connect(self.db_path) as conn:
            table = conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name='memory_vector_outbox'"
            ).fetchone()
        self.assertIsNotNone(table)

        memory_count = self.count_rows("memories")
        event_count = self.count_rows("memory_vector_outbox")
        with self.assertRaises(MemoryValidationError):
            self.add_memory(type="not-a-memory-type")
        self.assertEqual(self.count_rows("memories"), memory_count)
        self.assertEqual(
            self.count_rows("memory_vector_outbox"), event_count
        )

        self.worker.run_once()
        self.assertEqual(
            self.adapter.state[injected["memory_id"]]["content"], payload
        )

    # 19. outbox failure rolls back update, archive and delete
    def test_19_outbox_failure_rolls_back_memory_mutations(self):
        memory = self.add_memory(content="原始内容")
        initial_events = self.count_rows("memory_vector_outbox")

        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TRIGGER force_outbox_insert_failure
                BEFORE INSERT ON memory_vector_outbox
                BEGIN
                    SELECT RAISE(ABORT, 'forced outbox failure');
                END
                """
            )

        with self.assertRaises(MemoryStoreError):
            self.store.update_memory(
                memory["memory_id"], self.owner_id, content="不应写入"
            )
        current = self.store.get_memory(memory["memory_id"], self.owner_id)
        self.assertEqual(current["content"], "原始内容")
        self.assertEqual(current["content_version"], 1)

        with self.assertRaises(MemoryStoreError):
            self.store.archive_memory(memory["memory_id"], self.owner_id)
        self.assertEqual(
            self.store.get_memory(
                memory["memory_id"], self.owner_id
            )["status"],
            "candidate",
        )

        with self.assertRaises(MemoryStoreError):
            self.store.delete_memory(memory["memory_id"], self.owner_id)
        self.assertIsNotNone(
            self.store.get_memory(memory["memory_id"], self.owner_id)
        )
        self.assertEqual(
            self.count_rows("memory_vector_outbox"), initial_events
        )

        with sqlite3.connect(self.db_path) as conn:
            conn.execute("DROP TRIGGER force_outbox_insert_failure")
        updated = self.store.update_memory(
            memory["memory_id"], self.owner_id, content="恢复后可写入"
        )
        self.assertEqual(updated["content"], "恢复后可写入")
        self.assertEqual(
            self.count_rows("memory_vector_outbox"), initial_events + 1
        )

    # 20. permanent failure, capped retries, safe error text, graceful stop
    def test_20_permanent_failure_is_not_retried(self):
        memory = self.add_memory()
        self.adapter.errors = [PermanentSyncError("unsupported payload")]

        result = self.worker.run_once()
        self.assertEqual(result.failed, 1)
        event = self.fetch_events(memory_id=memory["memory_id"])[0]
        self.assertEqual(event["status"], OUTBOX_STATUS_FAILED)
        self.assertIsNotNone(event["processed_at"])
        self.assertEqual(
            event["last_error"],
            "PermanentSyncError: unsupported payload",
        )
        self.clock.advance(3600)
        self.assertEqual(self.worker.run_once().claimed, 0)

    def test_20b_max_attempts_caps_retries(self):
        memory = self.add_memory()
        adapter = FakeVectorAdapter()
        adapter.errors = [
            RetryableSyncError("transient-1"),
            RetryableSyncError("transient-2"),
            RetryableSyncError("transient-3"),
        ]
        worker = self.make_worker(
            "worker-capped",
            adapter,
            max_attempts=2,
            retry_base_seconds=1,
            retry_max_seconds=2,
        )

        first = worker.run_once()
        self.assertEqual(first.retried, 1)
        event = self.fetch_events(memory_id=memory["memory_id"])[0]
        self.assertEqual(event["attempts"], 1)
        self.assertEqual(event["status"], OUTBOX_STATUS_PENDING)

        self.clock.advance(2)
        second = worker.run_once()
        self.assertEqual(second.failed, 1)
        event = self.fetch_events(memory_id=memory["memory_id"])[0]
        self.assertEqual(event["status"], OUTBOX_STATUS_FAILED)
        self.assertEqual(event["attempts"], 2)

        self.clock.advance(3600)
        self.assertEqual(worker.run_once().claimed, 0)
        self.assertEqual(adapter.count(), 2)

    def test_20c_unknown_error_message_is_not_stored(self):
        memory = self.add_memory()
        self.adapter.errors = [
            RuntimeError("private content that must not be logged")
        ]

        result = self.worker.run_once()
        self.assertEqual(result.retried, 1)
        event = self.fetch_events(memory_id=memory["memory_id"])[0]
        self.assertEqual(event["last_error"], "RuntimeError")
        self.assertNotIn("private content", event["last_error"])

    def test_20d_graceful_stop_releases_unprocessed_events(self):
        self.add_memory(content="停一")
        self.add_memory(content="停二")
        self.add_memory(content="停三")
        stopped = {"done": False}

        def stop_after_first(operation, memory_id):
            if not stopped["done"]:
                stopped["done"] = True
                self.worker.stop()

        self.adapter.on_call = stop_after_first
        result = self.worker.run_once()

        self.assertEqual(result.claimed, 3)
        self.assertEqual(result.completed, 1)
        self.assertEqual(result.released, 2)
        statuses = [
            event["status"] for event in self.fetch_events()
        ]
        self.assertEqual(statuses.count(OUTBOX_STATUS_COMPLETED), 1)
        self.assertEqual(statuses.count(OUTBOX_STATUS_PENDING), 2)
        for event in self.fetch_events(status=OUTBOX_STATUS_PENDING):
            self.assertEqual(event["attempts"], 0)
            self.assertIsNone(event["claim_token"])
            self.assertEqual(
                event["last_error"], "worker stopped before processing"
            )

    def test_20e_run_until_idle_processes_finite_batches(self):
        for index in range(3):
            self.add_memory(content=f"批量 {index}")

        result = self.worker.run_until_idle(max_batches=5, limit=2)

        self.assertEqual(result.claimed, 3)
        self.assertEqual(result.completed, 3)
        self.assertEqual(
            len(self.fetch_events(status=OUTBOX_STATUS_COMPLETED)), 3
        )


    # 21. deterministic old-write/new-write race across two Workers
    def test_21_blocked_old_write_cannot_overwrite_new_content(self):
        memory = self.add_memory(content="版本一")
        store_a = self.new_store()
        store_b = self.new_store()
        adapter = BlockingFirstUpsertAdapter()
        self.addCleanup(adapter.release_upsert.set)
        worker_a = self.make_worker(
            "old-writer",
            adapter,
            store=store_a,
            heartbeat_enabled=False,
            lease_seconds=60,
        )
        worker_b = self.make_worker(
            "new-writer",
            adapter,
            store=store_b,
            heartbeat_enabled=False,
            lease_seconds=60,
        )

        result_a = {}
        errors_a = []
        thread_a = self.start_worker(worker_a, result_a, errors_a)
        self.wait_for(adapter.upsert_started)

        updated = self.store.update_memory(
            memory["memory_id"], self.owner_id, content="版本二"
        )
        self.assertEqual(updated["content_version"], 2)

        # Worker B cannot process while A owns the per-memory lock.
        result_b_blocked = worker_b.run_once()
        self.assertEqual(result_b_blocked.claimed, 0)
        self.assertEqual(adapter.count(), 0)
        self.assertEqual(adapter.state, {})
        pending_update = self.fetch_events(
            memory_id=memory["memory_id"], status=OUTBOX_STATUS_PENDING
        )
        self.assertEqual(len(pending_update), 1)

        adapter.release_upsert.set()
        thread_a.join(timeout=5)
        self.assertFalse(thread_a.is_alive())
        self.assertEqual(errors_a, [])
        self.assertEqual(result_a["completed"], 1)

        self.assertEqual(
            adapter.state[memory["memory_id"]]["content"], "版本一"
        )

        result_b = worker_b.run_once()
        self.assertEqual(result_b.completed, 1)
        self.assertEqual(
            adapter.state[memory["memory_id"]]["content"], "版本二"
        )
        self.assertEqual(
            adapter.state[memory["memory_id"]]["content_version"], 2
        )
        self.assertEqual(
            adapter.state[memory["memory_id"]]["owner_id"], self.owner_id
        )
        self.assertEqual(
            len(
                self.fetch_events(
                    memory_id=memory["memory_id"],
                    status=OUTBOX_STATUS_COMPLETED,
                )
            ),
            2,
        )
        sync_state = self.fetch_sync_state(memory["memory_id"])
        self.assertEqual(sync_state["index_state"], SYNC_STATE_PRESENT)
        self.assertEqual(sync_state["indexed_content_version"], 2)
        self.assertIsNone(self.fetch_memory_lock(memory["memory_id"]))

    # 22. same memory multiple events end at SQLite's latest state
    def test_22_same_memory_multiple_events_converge(self):
        memory = self.add_memory(content="第一版")
        self.store.update_memory(
            memory["memory_id"], self.owner_id, scope="shared"
        )
        self.store.update_memory(
            memory["memory_id"], self.owner_id, content="第二版"
        )

        result = self.worker.run_until_idle(max_batches=10)

        self.assertEqual(result.claimed, 3)
        self.assertEqual(result.completed, 3)
        events = self.fetch_events(memory_id=memory["memory_id"])
        self.assertEqual(
            [event["operation"] for event in events],
            [
                OUTBOX_OPERATION_UPSERT,
                OUTBOX_OPERATION_UPDATE_PAYLOAD,
                OUTBOX_OPERATION_UPSERT,
            ],
        )
        self.assertTrue(
            all(
                event["status"] == OUTBOX_STATUS_COMPLETED
                for event in events
            )
        )
        index_memory = self.adapter.state[memory["memory_id"]]
        self.assertEqual(index_memory["content"], "第二版")
        self.assertEqual(index_memory["content_version"], 2)
        self.assertEqual(index_memory["owner_id"], self.owner_id)
        self.assertEqual(index_memory["scope"], "shared")
        self.assertEqual(
            self.fetch_sync_state(memory["memory_id"])["index_state"],
            SYNC_STATE_PRESENT,
        )
        self.assertIsNone(self.fetch_memory_lock(memory["memory_id"]))

    # 23. different memory ids still run in parallel
    def test_23_different_memory_ids_process_in_parallel(self):
        first = self.add_memory(content="并行一")
        second = self.add_memory(content="并行二")
        store_a = self.new_store()
        store_b = self.new_store()
        adapter = BarrierUpsertAdapter(parties=2)
        worker_a = self.make_worker(
            "parallel-a",
            adapter,
            store=store_a,
            heartbeat_enabled=False,
            lease_seconds=60,
        )
        worker_b = self.make_worker(
            "parallel-b",
            adapter,
            store=store_b,
            heartbeat_enabled=False,
            lease_seconds=60,
        )

        result_a = {}
        result_b = {}
        errors_a = []
        errors_b = []
        thread_a = self.start_worker(
            worker_a, result_a, errors_a, limit=1
        )
        thread_b = self.start_worker(
            worker_b, result_b, errors_b, limit=1
        )
        thread_a.join(timeout=5)
        thread_b.join(timeout=5)

        self.assertFalse(thread_a.is_alive())
        self.assertFalse(thread_b.is_alive())
        self.assertEqual(errors_a, [])
        self.assertEqual(errors_b, [])
        self.assertEqual(result_a["completed"], 1)
        self.assertEqual(result_b["completed"], 1)
        self.assertIn(first["memory_id"], adapter.state)
        self.assertIn(second["memory_id"], adapter.state)
        self.assertEqual(
            len(
                self.fetch_events(status=OUTBOX_STATUS_COMPLETED)
            ),
            2,
        )

    # 24. delayed archive/delete event must not remove a restored memory
    def test_24_delayed_delete_does_not_remove_restored_memory(self):
        memory = self.add_memory(content="归档后恢复")
        self.worker.run_once()
        self.assertIn(memory["memory_id"], self.adapter.state)

        self.store.archive_memory(memory["memory_id"], self.owner_id)
        self.store.update_memory(
            memory["memory_id"], self.owner_id, status="active"
        )
        claimed = self.worker.claim_batch(limit=10)
        self.assertEqual(len(claimed), 2)

        restore_event = next(
            event
            for event in claimed
            if event.operation == OUTBOX_OPERATION_UPSERT
        )
        delete_event = next(
            event
            for event in claimed
            if event.operation == OUTBOX_OPERATION_DELETE
        )

        # Restore first, then execute the older delete afterwards.
        self.assertEqual(
            self.worker.process_claimed_event(restore_event), "completed"
        )
        self.assertEqual(
            self.worker.process_claimed_event(delete_event), "completed"
        )

        self.assertEqual(self.adapter.count("delete"), 0)
        indexed = self.adapter.state[memory["memory_id"]]
        self.assertEqual(indexed["content"], "归档后恢复")
        self.assertEqual(indexed["status"], "active")
        self.assertEqual(indexed["owner_id"], self.owner_id)
        self.assertEqual(
            self.store.get_memory(
                memory["memory_id"], self.owner_id
            )["status"],
            "active",
        )

    # 25. expired memory lock + blocked old Worker => later repair
    def test_25_expired_lock_old_writer_is_repaired(self):
        memory = self.add_memory(content="旧版本")
        store_a = self.new_store()
        store_b = self.new_store()
        adapter = BlockingFirstUpsertAdapter()
        self.addCleanup(adapter.release_upsert.set)
        worker_a = self.make_worker(
            "expired-a",
            adapter,
            store=store_a,
            heartbeat_enabled=False,
            lease_seconds=5,
            max_attempts=5,
            lock_retry_delay_seconds=0.1,
        )
        worker_b = self.make_worker(
            "expired-b",
            adapter,
            store=store_b,
            heartbeat_enabled=False,
            lease_seconds=5,
            max_attempts=5,
            lock_retry_delay_seconds=0.1,
        )

        result_a = {}
        errors_a = []
        thread_a = self.start_worker(worker_a, result_a, errors_a)
        self.wait_for(adapter.upsert_started)

        self.store.update_memory(
            memory["memory_id"], self.owner_id, content="新版本"
        )
        self.clock.advance(6)

        # B recovers the expired event/lock and writes the latest content.
        result_b = worker_b.run_once(limit=1)
        self.assertEqual(result_b.completed, 1)
        self.assertEqual(
            adapter.state[memory["memory_id"]]["content"], "新版本"
        )

        adapter.release_upsert.set()
        thread_a.join(timeout=5)
        self.assertFalse(thread_a.is_alive())
        self.assertEqual(errors_a, [])
        self.assertEqual(result_a["repair_scheduled"], 1)

        # A's late external write is stale, but A must not mark it completed;
        # it must leave a repair event and invalidate cached index state.
        self.assertEqual(
            adapter.state[memory["memory_id"]]["content"], "旧版本"
        )
        event_a = self.fetch_events(memory_id=memory["memory_id"])[0]
        self.assertEqual(event_a["status"], OUTBOX_STATUS_COMPLETED)
        repair_events = self.fetch_events(
            memory_id=memory["memory_id"], status=OUTBOX_STATUS_PENDING
        )
        self.assertTrue(
            any(
                event["operation"] == OUTBOX_OPERATION_UPSERT
                for event in repair_events
            )
        )
        self.assertEqual(
            self.fetch_sync_state(memory["memory_id"])["index_state"],
            SYNC_STATE_ABSENT,
        )

        repair_result = worker_b.run_until_idle(max_batches=10)
        self.assertGreaterEqual(repair_result.completed, 2)
        self.assertEqual(
            adapter.state[memory["memory_id"]]["content"], "新版本"
        )
        self.assertEqual(
            adapter.state[memory["memory_id"]]["content_version"], 2
        )
        sync_state = self.fetch_sync_state(memory["memory_id"])
        self.assertEqual(sync_state["index_state"], SYNC_STATE_PRESENT)
        self.assertEqual(sync_state["indexed_content_version"], 2)
        self.assertEqual(
            len(
                self.fetch_events(
                    memory_id=memory["memory_id"],
                    status=OUTBOX_STATUS_COMPLETED,
                )
            ),
            len(self.fetch_events(memory_id=memory["memory_id"])),
        )
        self.assertIsNone(self.fetch_memory_lock(memory["memory_id"]))

    # 26. simulated crash leaves expired event+lock; another Worker recovers
    def test_26_crashed_worker_lock_and_event_are_recovered(self):
        memory = self.add_memory(content="崩溃恢复")
        claimed = self.worker.claim_batch(limit=1)
        self.assertEqual(len(claimed), 1)
        event = claimed[0]

        now_text = format_utc_datetime(self.clock.value)
        lease_text = format_utc_datetime(
            self.clock.value + timedelta(seconds=5)
        )
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO memory_vector_sync_locks (
                    memory_id, owner_id, holder_id, holder_token,
                    acquired_at, heartbeat_at, lease_expires_at
                ) VALUES (?, ?, 'crashed-worker', 'crashed-token', ?, ?, ?)
                """,
                (
                    memory["memory_id"],
                    self.owner_id,
                    now_text,
                    now_text,
                    lease_text,
                ),
            )

        self.clock.advance(61)
        store_b = self.new_store()
        adapter_b = FakeVectorAdapter()
        worker_b = self.make_worker(
            "recovery-worker",
            adapter_b,
            store=store_b,
            heartbeat_enabled=False,
            lease_seconds=60,
            max_attempts=5,
        )

        result = worker_b.run_once(limit=1)

        self.assertEqual(result.completed, 1)
        recovered = self.fetch_one_event(event.event_id)
        self.assertEqual(recovered["status"], OUTBOX_STATUS_COMPLETED)
        self.assertEqual(recovered["attempts"], 2)
        self.assertIsNone(self.fetch_memory_lock(memory["memory_id"]))
        self.assertEqual(
            self.fetch_sync_state(memory["memory_id"])["index_state"],
            SYNC_STATE_PRESENT,
        )
        self.assertEqual(
            adapter_b.state[memory["memory_id"]]["content"], "崩溃恢复"
        )

    # 27. update_payload cannot silently run before vector creation
    def test_27_update_payload_before_upsert_falls_back_to_upsert(self):
        memory = self.add_memory(content="创建任务尚未执行")
        self.store.update_memory(
            memory["memory_id"], self.owner_id, scope="shared"
        )
        events = self.fetch_events(memory_id=memory["memory_id"])
        self.assertEqual(
            [event["operation"] for event in events],
            [OUTBOX_OPERATION_UPSERT, OUTBOX_OPERATION_UPDATE_PAYLOAD],
        )

        future = format_utc_datetime(
            self.clock.value + timedelta(seconds=100)
        )
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "UPDATE memory_vector_outbox SET next_retry_at = ? "
                "WHERE event_id = ?",
                (future, events[0]["event_id"]),
            )

        result = self.worker.run_once(limit=10)

        self.assertEqual(result.completed, 1)
        self.assertEqual(self.adapter.count("upsert"), 1)
        self.assertIn(memory["memory_id"], self.adapter.state)
        self.assertEqual(
            self.fetch_one_event(events[1]["event_id"])["status"],
            OUTBOX_STATUS_COMPLETED,
        )
        self.assertEqual(
            self.fetch_one_event(events[0]["event_id"])["status"],
            OUTBOX_STATUS_PENDING,
        )
        self.assertEqual(
            self.fetch_sync_state(memory["memory_id"])["index_state"],
            SYNC_STATE_PRESENT,
        )

        self.clock.advance(101)
        result = self.worker.run_once(limit=10)
        self.assertEqual(result.completed, 1)
        self.assertEqual(
            self.fetch_one_event(events[0]["event_id"])["status"],
            OUTBOX_STATUS_COMPLETED,
        )
        self.assertEqual(
            self.adapter.state[memory["memory_id"]]["scope"], "shared"
        )

    def test_27b_missing_point_on_update_payload_falls_back_to_upsert(self):
        memory = self.add_memory(content="回退创建向量")
        self.worker.run_once()
        self.assertEqual(self.adapter.count("upsert"), 1)

        self.store.update_memory(
            memory["memory_id"], self.owner_id, status="active"
        )
        self.adapter.errors = [VectorPointMissingError("missing point")]

        result = self.worker.run_once()

        self.assertEqual(result.completed, 1)
        self.assertEqual(self.adapter.count("update_payload"), 1)
        self.assertEqual(self.adapter.count("upsert"), 2)
        self.assertIn(memory["memory_id"], self.adapter.state)
        self.assertEqual(
            self.adapter.state[memory["memory_id"]]["status"], "active"
        )

    # 28. same-memory lock busy is deferred and retried without duplicate work
    def test_28_same_memory_lock_busy_is_deferred_then_retried(self):
        memory = self.add_memory(content="版本一")
        self.store.update_memory(
            memory["memory_id"], self.owner_id, content="版本二"
        )
        store_a = self.new_store()
        store_b = self.new_store()
        adapter = BlockingFirstUpsertAdapter()
        self.addCleanup(adapter.release_upsert.set)
        worker_a = self.make_worker(
            "busy-a",
            adapter,
            store=store_a,
            heartbeat_enabled=False,
            lease_seconds=60,
            lock_retry_delay_seconds=0.1,
        )
        worker_b = self.make_worker(
            "busy-b",
            adapter,
            store=store_b,
            heartbeat_enabled=False,
            lease_seconds=60,
            lock_retry_delay_seconds=0.1,
        )

        claimed_a = worker_a.claim_batch(limit=1)
        claimed_b = worker_b.claim_batch(limit=1)
        self.assertEqual(len(claimed_a), 1)
        self.assertEqual(len(claimed_b), 1)
        self.assertNotEqual(
            claimed_a[0].event_id, claimed_b[0].event_id
        )

        result_a = {}
        errors_a = []
        thread_a = self.start_claimed_event(
            worker_a, claimed_a[0], result_a, errors_a
        )
        self.wait_for(adapter.upsert_started)

        outcome_b = worker_b.process_claimed_event(claimed_b[0])
        self.assertEqual(outcome_b, "deferred")
        deferred_event = self.fetch_one_event(claimed_b[0].event_id)
        self.assertEqual(deferred_event["status"], OUTBOX_STATUS_PENDING)
        self.assertEqual(deferred_event["attempts"], 0)
        self.assertIsNone(deferred_event["claim_token"])

        adapter.release_upsert.set()
        thread_a.join(timeout=5)
        self.assertFalse(thread_a.is_alive())
        self.assertEqual(errors_a, [])
        self.assertEqual(result_a["outcome"], "completed")

        self.clock.advance(0.2)
        result_b = worker_b.run_once(limit=1)
        self.assertEqual(result_b.completed, 1)
        self.assertEqual(
            adapter.state[memory["memory_id"]]["content"], "版本二"
        )
        self.assertEqual(
            len(
                self.fetch_events(
                    memory_id=memory["memory_id"],
                    status=OUTBOX_STATUS_COMPLETED,
                )
            ),
            2,
        )
        self.assertIsNone(self.fetch_memory_lock(memory["memory_id"]))


    # 29. heartbeat renewal extends both the memory lock and event claim
    def test_29_heartbeat_renewal_extends_lock_and_claim(self):
        memory = self.add_memory(content="心跳测试")
        claimed = self.worker.claim_batch(limit=1)
        event = claimed[0]
        lock = self.worker._try_acquire_memory_lock(event)
        self.assertIsNotNone(lock)

        initial_lock = self.fetch_memory_lock(memory["memory_id"])
        initial_event = self.fetch_one_event(event.event_id)
        self.clock.advance(30)

        self.assertTrue(self.worker._renew_lock_and_claim(lock))

        renewed_lock = self.fetch_memory_lock(memory["memory_id"])
        renewed_event = self.fetch_one_event(event.event_id)
        self.assertGreater(
            renewed_lock["lease_expires_at"],
            initial_lock["lease_expires_at"],
        )
        self.assertGreater(
            renewed_lock["heartbeat_at"], initial_lock["heartbeat_at"]
        )
        self.assertEqual(
            renewed_lock["holder_token"], lock.holder_token
        )
        self.assertEqual(
            renewed_event["lease_expires_at"],
            renewed_lock["lease_expires_at"],
        )
        self.assertTrue(self.worker._release_memory_lock(lock))
        self.assertIsNone(self.fetch_memory_lock(memory["memory_id"]))


    # 30. P0: completion must not publish sync state without valid claim rights
    def test_30_mark_completed_rejects_claim_token_mismatch(self):
        memory = self.add_memory(content="P0 claim token")
        event = self.worker.claim_batch(limit=1)[0]
        plan = self.worker._plan_sync(
            event,
            self.store.get_memory(memory["memory_id"], self.owner_id),
        )

        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "UPDATE memory_vector_outbox SET claim_token = 'stolen' "
                "WHERE event_id = ?",
                (event.event_id,),
            )

        self.assertFalse(self.worker._mark_completed(event, plan))
        self.assertIsNone(self.fetch_sync_state(memory["memory_id"]))
        current = self.fetch_one_event(event.event_id)
        self.assertEqual(current["status"], OUTBOX_STATUS_PROCESSING)
        self.assertNotEqual(current["claim_token"], event.claim_token)

    def test_30b_mark_completed_rejects_claimed_by_mismatch(self):
        memory = self.add_memory(content="P0 claimed_by")
        event = self.worker.claim_batch(limit=1)[0]
        plan = self.worker._plan_sync(
            event,
            self.store.get_memory(memory["memory_id"], self.owner_id),
        )

        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "UPDATE memory_vector_outbox SET claimed_by = 'other-worker' "
                "WHERE event_id = ?",
                (event.event_id,),
            )

        self.assertFalse(self.worker._mark_completed(event, plan))
        self.assertIsNone(self.fetch_sync_state(memory["memory_id"]))

    def test_30c_mark_completed_rejects_expired_lease(self):
        memory = self.add_memory(content="P0 expired lease")
        event = self.worker.claim_batch(limit=1)[0]
        plan = self.worker._plan_sync(
            event,
            self.store.get_memory(memory["memory_id"], self.owner_id),
        )

        self.clock.advance(61)

        self.assertFalse(self.worker._mark_completed(event, plan))
        self.assertIsNone(self.fetch_sync_state(memory["memory_id"]))
        self.assertEqual(
            self.fetch_one_event(event.event_id)["status"],
            OUTBOX_STATUS_PROCESSING,
        )

    def test_30d_expired_lease_cannot_be_revived_by_heartbeat(self):
        memory = self.add_memory(content="P0 heartbeat revival")
        event = self.worker.claim_batch(limit=1)[0]
        lock = self.worker._try_acquire_memory_lock(event)
        self.assertIsNotNone(lock)

        self.clock.advance(61)
        self.assertFalse(self.worker._renew_lock_and_claim(lock))

        expired_lock = self.fetch_memory_lock(memory["memory_id"])
        expired_event = self.fetch_one_event(event.event_id)
        self.assertLessEqual(
            expired_lock["lease_expires_at"],
            format_utc_datetime(self.clock.value),
        )
        self.assertLessEqual(
            expired_event["lease_expires_at"],
            format_utc_datetime(self.clock.value),
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)

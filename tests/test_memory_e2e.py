import importlib.util
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.memory.embedding_service import Qwen3EmbeddingService
from core.memory.memory_retriever import MemoryRetriever
from core.memory.memory_store import MemoryStore
from core.memory.outbox_worker import VectorOutboxWorker
from core.memory.qdrant_adapter import QdrantVectorIndexAdapter
from core.memory.vector_outbox import RetryableSyncError
from core.memory.vector_rebuild import enqueue_rebuild_events
from tests.memory_vector_test_support import KeywordEmbeddingService

try:
    import qdrant_client  # noqa: F401
    HAS_QDRANT = True
except Exception:
    HAS_QDRANT = False

HAS_TORCH = (
    importlib.util.find_spec("torch") is not None
    and importlib.util.find_spec("transformers") is not None
)
RUN_REAL = os.environ.get("TIANBAO_RUN_REAL_VECTOR_E2E") == "1"


class Clock:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += timedelta(seconds=seconds)


class FlakyAdapter:
    def __init__(self, wrapped):
        self.wrapped = wrapped
        self.fail_upsert = 0
        self.fail_update_payload = 0
        self.fail_delete = 0

    def _maybe_fail(self, kind):
        remaining = getattr(self, f"fail_{kind}")
        if remaining > 0:
            setattr(self, f"fail_{kind}", remaining - 1)
            raise RetryableSyncError(f"simulated qdrant outage: {kind}")

    def upsert(self, memory):
        self._maybe_fail("upsert")
        return self.wrapped.upsert(memory)

    def update_payload(self, memory):
        self._maybe_fail("update_payload")
        return self.wrapped.update_payload(memory)

    def delete(self, memory_id):
        self._maybe_fail("delete")
        return self.wrapped.delete(memory_id)


@unittest.skipUnless(HAS_QDRANT, "qdrant-client not installed in this interpreter")
class VectorMemoryE2ETests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.db_path = Path(self.temp_dir.name) / "memory.db"
        self.store = MemoryStore(self.db_path)
        self.addCleanup(self.store.close)
        self.embedding = KeywordEmbeddingService()
        self.adapter = QdrantVectorIndexAdapter.from_local(
            Path(self.temp_dir.name) / "qdrant",
            self.embedding,
            collection_name="e2e_memories",
        )
        self.addCleanup(self.adapter.close)
        self.clock = Clock(datetime.now(timezone.utc) + timedelta(seconds=10))
        self.worker = self.make_worker("e2e-worker")
        self.retriever = MemoryRetriever(
            self.store,
            self.embedding,
            self.adapter,
        )
        self._source = 0

    def make_worker(self, worker_id, adapter=None, **overrides):
        options = {
            "worker_id": worker_id,
            "batch_size": 20,
            "lease_seconds": 30,
            "max_attempts": 3,
            "retry_base_seconds": 5,
            "retry_max_seconds": 30,
            "heartbeat_interval_seconds": 10,
            "lock_retry_delay_seconds": 0.1,
            "now_fn": self.clock,
        }
        options.update(overrides)
        return VectorOutboxWorker(
            self.store,
            adapter or self.adapter,
            **options,
        )

    def add_memory(self, owner_id, content, **overrides):
        self._source += 1
        fields = {
            "owner_id": owner_id,
            "type": "preference",
            "content": content,
            "source_message_id": f"e2e_{self._source:04d}",
            "importance": 0.7,
            "status": "active",
        }
        fields.update(overrides)
        return self.store.add_memory(**fields)

    def sync(self, worker=None):
        result = (worker or self.worker).run_until_idle(max_batches=20)
        self.assertEqual(result.failed, 0)
        return result

    def events(self, memory_id=None):
        sql = "SELECT * FROM memory_vector_outbox"
        params = ()
        if memory_id is not None:
            sql += " WHERE memory_id = ?"
            params = (memory_id,)
        sql += " ORDER BY event_id"
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(sql, params).fetchall()]

    def test_owner_isolation_and_chinese_retrieval(self):
        cake = self.add_memory("zaizai", "仔仔喜欢吃草莓蛋糕")
        milk = self.add_memory("zhuzhu", "猪猪喜欢喝热牛奶")
        self.sync()

        self.assertEqual(self.adapter.count(), 2)
        results = self.retriever.search_memories(
            "仔仔喜欢什么甜点？", "zaizai"
        )
        self.assertTrue(results)
        self.assertEqual(results[0].memory_id, cake["memory_id"])
        self.assertEqual(results[0].memory["content"], "仔仔喜欢吃草莓蛋糕")
        contents = [result.memory["content"] for result in results]
        self.assertNotIn("猪猪喜欢喝热牛奶", contents)

        other_results = self.retriever.search_memories(
            "仔仔喜欢什么甜点？", "zhuzhu"
        )
        other_contents = [result.memory["content"] for result in other_results]
        self.assertNotIn("仔仔喜欢吃草莓蛋糕", other_contents)
        self.assertIn("猪猪喜欢喝热牛奶", other_contents)
        self.assertEqual(milk["owner_id"], "zhuzhu")

    def test_content_update_converges_to_sqlite_latest(self):
        memory = self.add_memory("zaizai", "仔仔喜欢草莓蛋糕")
        self.sync()
        self.store.update_memory(
            memory["memory_id"], "zaizai", content="仔仔现在更喜欢巧克力蛋糕"
        )
        self.store.update_memory(
            memory["memory_id"], "zaizai", content="仔仔最喜欢巧克力甜点"
        )
        self.sync()

        results = self.retriever.search_memories(
            "仔仔现在喜欢什么蛋糕？", "zaizai"
        )
        self.assertTrue(results)
        contents = [result.memory["content"] for result in results]
        self.assertIn("仔仔最喜欢巧克力甜点", contents)
        self.assertNotIn("仔仔喜欢草莓蛋糕", contents)
        record = self.adapter._retrieve_point(
            memory["memory_id"], with_vectors=False
        )
        self.assertEqual(record.payload["content_version"], 3)
        self.assertFalse(results[0].stale_index)

    def test_archive_and_delete_are_not_retrievable(self):
        archived = self.add_memory("zaizai", "仔仔喜欢吃草莓蛋糕")
        deleted = self.add_memory("zhuzhu", "猪猪喜欢喝热牛奶")
        self.sync()
        self.assertEqual(self.adapter.count(), 2)

        self.store.archive_memory(archived["memory_id"], "zaizai")
        self.sync()
        self.assertEqual(
            self.retriever.search_memories("仔仔喜欢什么甜点？", "zaizai"),
            [],
        )

        self.store.update_memory(
            archived["memory_id"], "zaizai", status="active"
        )
        self.sync()
        restored = self.retriever.search_memories(
            "仔仔喜欢什么甜点？", "zaizai"
        )
        self.assertEqual(
            [item.memory_id for item in restored], [archived["memory_id"]]
        )

        # Delete SQLite before the worker has deleted the vector.  Qdrant still
        # contains a point, but retrieval must fail closed via SQLite recheck.
        self.assertTrue(self.store.delete_memory(deleted["memory_id"], "zhuzhu"))
        self.assertEqual(self.adapter.count(), 2)
        self.assertEqual(
            self.retriever.search_memories("猪猪喜欢喝什么？", "zhuzhu"),
            [],
        )
        self.sync()
        self.assertEqual(self.adapter.count(), 1)

    def test_qdrant_local_client_restart_retries(self):
        memory = self.add_memory("zaizai", "仔仔喜欢吃草莓蛋糕")
        qdrant_path = Path(self.temp_dir.name) / "qdrant"
        self.adapter.close()

        result = self.worker.run_once()
        self.assertEqual(result.retried, 1)
        self.assertIsNotNone(
            self.store.get_memory(memory["memory_id"], "zaizai")
        )
        self.clock.advance(6)

        reopened = QdrantVectorIndexAdapter.from_local(
            qdrant_path,
            self.embedding,
            collection_name="e2e_memories",
        )
        self.addCleanup(reopened.close)
        reopened_worker = self.make_worker(
            "restart-worker", adapter=reopened
        )
        result = reopened_worker.run_once()
        self.assertEqual(result.completed, 1)
        self.assertEqual(reopened.count(), 1)
        retriever = MemoryRetriever(self.store, self.embedding, reopened)
        results = retriever.search_memories(
            "仔仔喜欢什么甜点？", "zaizai"
        )
        self.assertEqual(
            [item.memory_id for item in results], [memory["memory_id"]]
        )

    def test_rebuild_after_index_loss(self):
        memory = self.add_memory("zaizai", "仔仔喜欢吃草莓蛋糕")
        self.sync()
        self.assertEqual(self.adapter.count(), 1)

        self.adapter.client.delete_collection("e2e_memories")
        self.adapter.ensure_collection()
        self.assertEqual(self.adapter.count(), 0)

        counts = enqueue_rebuild_events(self.store, include_archived=True)
        self.assertEqual(counts["upsert"], 1)
        result = self.sync()
        self.assertEqual(result.completed, 1)
        self.assertEqual(self.adapter.count(), 1)
        found = self.retriever.search_memories(
            "仔仔喜欢什么甜点？", "zaizai"
        )
        self.assertEqual([item.memory_id for item in found], [memory["memory_id"]])

    def test_qdrant_failure_retries_add_update_delete(self):
        flaky = FlakyAdapter(self.adapter)
        worker = self.make_worker("flaky-worker", adapter=flaky)
        memory = self.add_memory("zaizai", "仔仔喜欢吃草莓蛋糕")
        flaky.fail_upsert = 1

        first = worker.run_once()
        self.assertEqual(first.retried, 1)
        self.assertEqual(self.adapter.count(), 0)
        self.assertIsNotNone(
            self.store.get_memory(memory["memory_id"], "zaizai")
        )
        pending = [
            event
            for event in self.events(memory["memory_id"])
            if event["status"] == "pending"
        ]
        self.assertEqual(len(pending), 1)

        self.clock.advance(6)
        self.assertEqual(worker.run_once().completed, 1)
        self.assertEqual(self.adapter.count(), 1)

        flaky.fail_update_payload = 1
        self.store.update_memory(memory["memory_id"], "zaizai", scope="shared")
        first = worker.run_once()
        self.assertEqual(first.retried, 1)
        self.clock.advance(6)
        self.assertEqual(worker.run_once().completed, 1)
        record = self.adapter._retrieve_point(
            memory["memory_id"], with_vectors=False
        )
        self.assertEqual(record.payload["scope"], "shared")

        flaky.fail_delete = 1
        self.store.delete_memory(memory["memory_id"], "zaizai")
        first = worker.run_once()
        self.assertEqual(first.retried, 1)
        self.assertEqual(self.adapter.count(), 1)
        self.clock.advance(6)
        self.assertEqual(worker.run_once().completed, 1)
        self.assertEqual(self.adapter.count(), 0)


@unittest.skipUnless(
    RUN_REAL and HAS_QDRANT and HAS_TORCH,
    "set TIANBAO_RUN_REAL_VECTOR_E2E=1 with qdrant-client/torch/transformers",
)
class RealQwenQdrantE2ETests(unittest.TestCase):
    def test_real_qwen_semantic_memory_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = MemoryStore(root / "memory.db")
            model = os.environ.get(
                "TIANBAO_EMBEDDING_MODEL",
                "Qwen/Qwen3-Embedding-0.6B",
            )
            device = os.environ.get("TIANBAO_EMBEDDING_DEVICE", "cpu")
            embedding = Qwen3EmbeddingService(
                model,
                device=device,
                max_length=512,
                batch_size=4,
                local_files_only=os.environ.get(
                    "TIANBAO_EMBEDDING_LOCAL_ONLY", "1"
                ) == "1",
            )
            embedding.load()
            adapter = QdrantVectorIndexAdapter.from_local(
                root / "qdrant",
                embedding,
                collection_name="real_e2e_memories",
            )
            clock = Clock(datetime.now(timezone.utc) + timedelta(seconds=10))
            worker = VectorOutboxWorker(
                store,
                adapter,
                worker_id="real-e2e-worker",
                batch_size=20,
                lease_seconds=30,
                max_attempts=3,
                retry_base_seconds=5,
                retry_max_seconds=30,
                heartbeat_interval_seconds=10,
                lock_retry_delay_seconds=0.1,
                now_fn=clock,
            )
            try:
                cake = store.add_memory(
                    owner_id="zaizai",
                    type="preference",
                    content="仔仔喜欢吃草莓蛋糕",
                    source_message_id="real_cake",
                    importance=0.7,
                    status="active",
                )
                store.add_memory(
                    owner_id="zhuzhu",
                    type="preference",
                    content="猪猪喜欢喝热牛奶",
                    source_message_id="real_milk",
                    importance=0.7,
                    status="active",
                )
                result = worker.run_until_idle(max_batches=20)
                self.assertEqual(result.completed, 2)
                self.assertEqual(result.failed, 0)

                retriever = MemoryRetriever(store, embedding, adapter)
                hits = retriever.search_memories(
                    "仔仔喜欢什么甜点？", "zaizai", top_k=3
                )
                print("\nREAL_E2E_EMBEDDING_INFO", embedding.info())
                print("REAL_E2E_TOP", [hit.as_dict() for hit in hits])
                self.assertTrue(hits)
                self.assertEqual(hits[0].memory_id, cake["memory_id"])
                self.assertEqual(hits[0].memory["content"], "仔仔喜欢吃草莓蛋糕")
                self.assertNotIn(
                    "猪猪喜欢喝热牛奶",
                    [hit.memory["content"] for hit in hits],
                )

                other = retriever.search_memories(
                    "仔仔喜欢什么甜点？", "zhuzhu", top_k=3
                )
                self.assertNotIn(
                    "仔仔喜欢吃草莓蛋糕",
                    [hit.memory["content"] for hit in other],
                )

                store.update_memory(
                    cake["memory_id"],
                    "zaizai",
                    content="仔仔现在更喜欢巧克力蛋糕",
                )
                worker.run_until_idle(max_batches=20)
                updated = retriever.search_memories(
                    "仔仔现在喜欢什么蛋糕？", "zaizai", top_k=3
                )
                self.assertTrue(updated)
                self.assertEqual(
                    updated[0].memory["content"],
                    "仔仔现在更喜欢巧克力蛋糕",
                )

                store.archive_memory(cake["memory_id"], "zaizai")
                worker.run_until_idle(max_batches=20)
                self.assertEqual(
                    retriever.search_memories(
                        "仔仔喜欢什么蛋糕？", "zaizai", top_k=3
                    ),
                    [],
                )
            finally:
                adapter.close()
                store.close()
                embedding.unload()


if __name__ == "__main__":
    unittest.main(verbosity=2)

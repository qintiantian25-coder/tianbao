import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.memory.memory_retriever import MemoryRetriever, search_memories
from core.memory.memory_store import MemoryStore
from tests.memory_vector_test_support import (
    FakeVectorIndex,
    KeywordEmbeddingService,
)


class MemoryRetrieverTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.db_path = Path(self.temp_dir.name) / "memory.db"
        self.store = MemoryStore(self.db_path)
        self.addCleanup(self.store.close)
        self.embedding = KeywordEmbeddingService()
        self.index = FakeVectorIndex()
        self.retriever = MemoryRetriever(
            self.store,
            self.embedding,
            self.index,
            candidate_multiplier=4,
        )
        self.owner_id = "zaizai"
        self.other_owner_id = "zhuzhu"
        self._source = 0

    def add_memory(self, owner_id=None, content="仔仔喜欢吃草莓蛋糕", **overrides):
        self._source += 1
        fields = {
            "owner_id": owner_id or self.owner_id,
            "type": "preference",
            "content": content,
            "source_message_id": f"test_{self._source:04d}",
            "importance": 0.7,
            "status": "active",
        }
        fields.update(overrides)
        return self.store.add_memory(**fields)

    @staticmethod
    def hit(memory_id, score, payload=None):
        return {
            "memory_id": memory_id,
            "score": score,
            "payload": payload or {},
        }

    def test_returns_relevant_active_memory_and_records_filter_config(self):
        cake = self.add_memory()
        self.index.hits = [
            self.hit(
                cake["memory_id"],
                0.93,
                {
                    "owner_id": self.owner_id,
                    "status": "active",
                    "scope": "private",
                    "content_version": 1,
                },
            )
        ]

        results = self.retriever.search_memories(
            "仔仔喜欢什么甜点？", self.owner_id, top_k=3
        )

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].memory_id, cake["memory_id"])
        self.assertEqual(results[0].memory["content"], "仔仔喜欢吃草莓蛋糕")
        self.assertAlmostEqual(results[0].score, 0.93)
        payload = results[0].as_dict()
        self.assertEqual(payload["owner_id"], self.owner_id)
        self.assertEqual(payload["source"], "qdrant")
        self.assertTrue(payload["explanation"]["sqlite_owner_verified"])
        self.assertEqual(self.embedding.query_calls, ["仔仔喜欢什么甜点？"])
        call = self.index.calls[0]
        self.assertEqual(call["owner_id"], self.owner_id)
        self.assertEqual(call["limit"], 12)
        self.assertEqual(call["allowed_statuses"], ("active",))

    def test_other_owner_vector_never_crosses_boundary(self):
        cake = self.add_memory()
        milk = self.add_memory(
            owner_id=self.other_owner_id,
            content="猪猪喜欢喝热牛奶",
        )
        self.index.hits = [
            self.hit(
                cake["memory_id"],
                0.8,
                {
                    "owner_id": self.owner_id,
                    "status": "active",
                    "content_version": 1,
                },
            ),
            self.hit(
                milk["memory_id"],
                0.99,
                {
                    "owner_id": self.other_owner_id,
                    "status": "active",
                    "content_version": 1,
                },
            ),
        ]

        results = self.retriever.search_memories("喜欢什么？", self.owner_id)

        self.assertEqual([result.memory_id for result in results], [cake["memory_id"]])
        self.assertNotIn(
            "猪猪喜欢喝热牛奶",
            [result.memory["content"] for result in results],
        )

    def test_deleted_archived_and_candidate_are_dropped_by_default(self):
        active = self.add_memory(content="有效活跃记忆")
        candidate = self.add_memory(content="候选记忆", status="candidate")
        archived = self.add_memory(content="归档记忆")
        deleted = self.add_memory(content="删除记忆")
        self.store.archive_memory(archived["memory_id"], self.owner_id)
        self.assertTrue(
            self.store.delete_memory(deleted["memory_id"], self.owner_id)
        )
        self.index.hits = [
            self.hit(active["memory_id"], 0.5),
            self.hit(candidate["memory_id"], 0.9),
            self.hit(archived["memory_id"], 1.0),
            self.hit(deleted["memory_id"], 1.1),
        ]

        results = self.retriever.search_memories("记忆", self.owner_id)

        self.assertEqual([result.memory_id for result in results], [active["memory_id"]])

    def test_stale_payload_returns_sqlite_latest_content(self):
        memory = self.add_memory(content="旧内容")
        updated = self.store.update_memory(
            memory["memory_id"], self.owner_id, content="新内容"
        )
        self.index.hits = [
            self.hit(
                memory["memory_id"],
                0.88,
                {
                    "owner_id": self.owner_id,
                    "status": "active",
                    "content_version": 1,
                },
            )
        ]

        results = self.retriever.search_memories("内容", self.owner_id)

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].memory["content"], "新内容")
        self.assertEqual(results[0].memory["content_version"], 2)
        self.assertTrue(results[0].stale_index)
        self.assertEqual(results[0].indexed_content_version, 1)
        self.assertEqual(updated["content_version"], 2)

    def test_candidate_can_be_enabled_explicitly(self):
        candidate = self.add_memory(content="候选记忆", status="candidate")
        self.index.hits = [self.hit(candidate["memory_id"], 0.7)]

        default_results = self.retriever.search_memories("记忆", self.owner_id)
        self.assertEqual(default_results, [])

        expanded = MemoryRetriever(
            self.store,
            self.embedding,
            self.index,
            allowed_statuses=("active", "candidate"),
        )
        results = expanded.search_memories("记忆", self.owner_id)
        self.assertEqual([result.memory_id for result in results], [candidate["memory_id"]])

    def test_scope_filter_and_shared_owner_isolation(self):
        private = self.add_memory(content="私人记忆", scope="private")
        shared = self.add_memory(content="共享范围记忆", scope="shared")
        self.index.hits = [
            self.hit(private["memory_id"], 0.8),
            self.hit(shared["memory_id"], 0.9),
        ]

        default_results = self.retriever.search_memories("记忆", self.owner_id)
        self.assertEqual(
            {result.memory_id for result in default_results},
            {private["memory_id"], shared["memory_id"]},
        )

        private_only = MemoryRetriever(
            self.store,
            self.embedding,
            self.index,
            allowed_scopes=("private",),
        )
        results = private_only.search_memories("记忆", self.owner_id)
        self.assertEqual([result.memory_id for result in results], [private["memory_id"]])

    def test_payload_owner_mismatch_is_dropped_even_if_sqlite_exists(self):
        memory = self.add_memory()
        self.index.hits = [
            self.hit(
                memory["memory_id"],
                0.9,
                {
                    "owner_id": self.other_owner_id,
                    "status": "active",
                    "content_version": 1,
                },
            )
        ]

        self.assertEqual(
            self.retriever.search_memories("查询", self.owner_id), []
        )

    def test_results_are_sorted_deduplicated_and_limited(self):
        first = self.add_memory(content="第一")
        second = self.add_memory(content="第二")
        self.index.hits = [
            self.hit(first["memory_id"], 0.4),
            self.hit(second["memory_id"], 0.9),
            self.hit(first["memory_id"], 0.8),
        ]

        results = self.retriever.search_memories("查询", self.owner_id, top_k=1)

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].memory_id, second["memory_id"])

    def test_invalid_inputs_are_rejected(self):
        with self.assertRaises(ValueError):
            self.retriever.search_memories("", self.owner_id)
        with self.assertRaises(ValueError):
            self.retriever.search_memories("abc", "")
        with self.assertRaises(ValueError):
            self.retriever.search_memories("abc", self.owner_id, top_k=0)
        with self.assertRaises(ValueError):
            self.retriever.search_memories("abc", self.owner_id, top_k=51)

        # A SQL-looking string is never treated as an authorization shortcut.
        memory = self.add_memory()
        self.index.hits = [self.hit(memory["memory_id"], 0.9)]
        injection_owner = "zaizai' OR '1'='1' --"
        self.assertEqual(
            self.retriever.search_memories("abc", injection_owner), []
        )

    def test_search_memories_wrapper_returns_serializable_dicts(self):
        memory = self.add_memory()
        self.index.hits = [self.hit(memory["memory_id"], 0.77)]

        results = search_memories(
            self.store,
            self.embedding,
            self.index,
            "查询",
            self.owner_id,
            top_k=2,
        )

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["content"], memory["content"])
        self.assertIsInstance(results[0]["score"], float)
        self.assertNotIn("content", self.index.hits[0]["payload"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

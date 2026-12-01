import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.memory.hybrid_retriever import (
    HybridMemoryRetriever,
    KeywordMemoryIndex,
)
from core.memory.memory_store import MemoryStore
from tests.memory_vector_test_support import (
    FakeVectorIndex,
    KeywordEmbeddingService,
)


class HybridMemoryRetrieverTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.store = MemoryStore(Path(self.temp_dir.name) / "memory.db")
        self.addCleanup(self.store.close)
        self.embedding = KeywordEmbeddingService()
        self.index = FakeVectorIndex()
        self.keyword = KeywordMemoryIndex(self.store)
        self.owner_id = "zaizai"
        self.other_owner_id = "zhuzhu"
        self._source = 0

    def add_memory(self, content, owner_id=None, **overrides):
        self._source += 1
        fields = {
            "owner_id": owner_id or self.owner_id,
            "type": "preference",
            "content": content,
            "source_message_id": f"hybrid_{self._source:04d}",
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

    def test_keyword_index_finds_chinese_trigrams(self):
        cake = self.add_memory("仔仔喜欢吃草莓蛋糕")
        self.add_memory("猪猪喜欢喝热牛奶", owner_id=self.other_owner_id)

        exact = self.keyword.search("草莓蛋糕", self.owner_id)
        question = self.keyword.search("仔仔喜欢什么甜点", self.owner_id)

        self.assertEqual([hit.memory["memory_id"] for hit in exact], [cake["memory_id"]])
        self.assertEqual(
            [hit.memory["memory_id"] for hit in question], [cake["memory_id"]]
        )
        self.assertEqual(
            self.keyword.search("草莓蛋糕", self.other_owner_id), []
        )

    def test_keyword_index_omits_archived_and_deleted(self):
        archived = self.add_memory("仔仔喜欢吃草莓蛋糕")
        deleted = self.add_memory("仔仔喜欢甜点")
        self.store.archive_memory(archived["memory_id"], self.owner_id)
        self.store.delete_memory(deleted["memory_id"], self.owner_id)

        self.assertEqual(self.keyword.search("草莓蛋糕", self.owner_id), [])
        self.assertEqual(self.keyword.search("甜点", self.owner_id), [])

    def test_short_cjk_query_has_no_trigram_keyword_hit(self):
        self.add_memory("仔仔喜欢吃草莓蛋糕")
        self.assertEqual(self.keyword.search("甜点", self.owner_id), [])

    def test_hybrid_fuses_semantic_and_keyword_sources(self):
        cake = self.add_memory("仔仔喜欢吃草莓蛋糕")
        self.index.hits = [
            self.hit(
                cake["memory_id"],
                0.6,
                {"owner_id": self.owner_id, "content_version": 1},
            )
        ]
        hybrid = HybridMemoryRetriever(
            self.store,
            self.embedding,
            self.index,
            semantic_weight=1.0,
            keyword_weight=0.7,
            rrf_k=60,
        )

        results = hybrid.search_memories("仔仔喜欢什么甜点", self.owner_id)

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].memory_id, cake["memory_id"])
        self.assertEqual(results[0].sources, ("semantic", "keyword"))
        expected = 1.0 / 61 + 0.7 / 61
        self.assertAlmostEqual(results[0].score, expected)
        payload = results[0].as_dict()
        self.assertEqual(payload["explanation"]["fusion"], "rrf")
        self.assertEqual(payload["sources"], ["semantic", "keyword"])

    def test_keyword_only_and_semantic_only(self):
        cake = self.add_memory("仔仔喜欢吃草莓蛋糕")
        semantic_index = FakeVectorIndex()
        hybrid = HybridMemoryRetriever(
            self.store,
            self.embedding,
            semantic_index,
        )

        keyword_only = hybrid.search_memories("草莓蛋糕", self.owner_id)
        self.assertEqual(len(keyword_only), 1)
        self.assertEqual(keyword_only[0].sources, ("keyword",))

        semantic_index.hits = [
            self.hit(
                cake["memory_id"],
                0.9,
                {"owner_id": self.owner_id, "content_version": 1},
            )
        ]
        # Two-character CJK query has no trigram keyword candidates.
        semantic_only = hybrid.search_memories("甜点", self.owner_id)
        self.assertEqual(len(semantic_only), 1)
        self.assertEqual(semantic_only[0].sources, ("semantic",))

    def test_hybrid_filters_other_owner_archived_and_deleted(self):
        other = self.add_memory("猪猪喜欢喝热牛奶", owner_id=self.other_owner_id)
        archived = self.add_memory("仔仔喜欢吃草莓蛋糕")
        active = self.add_memory("仔仔喜欢吃巧克力蛋糕")
        self.store.archive_memory(archived["memory_id"], self.owner_id)
        self.index.hits = [
            self.hit(other["memory_id"], 1.0, {"owner_id": self.other_owner_id}),
            self.hit(archived["memory_id"], 0.99, {"owner_id": self.owner_id}),
            self.hit(active["memory_id"], 0.4, {"owner_id": self.owner_id}),
        ]
        hybrid = HybridMemoryRetriever(
            self.store, self.embedding, self.index
        )

        results = hybrid.search_memories("仔仔喜欢什么蛋糕", self.owner_id)

        self.assertEqual([result.memory_id for result in results], [active["memory_id"]])

    def test_rrf_prefers_semantic_rank_one_when_keyword_rank_one_differs(self):
        cake = self.add_memory("仔仔喜欢吃草莓蛋糕")
        robot = self.add_memory("机器人今天很正常")
        self.index.hits = [
            self.hit(cake["memory_id"], 0.95, {"owner_id": self.owner_id}),
        ]
        hybrid = HybridMemoryRetriever(
            self.store,
            self.embedding,
            self.index,
            semantic_weight=1.0,
            keyword_weight=0.7,
        )

        results = hybrid.search_memories("机器人", self.owner_id)

        # robot is keyword rank 1; cake is semantic rank 1.
        self.assertEqual(results[0].memory_id, cake["memory_id"])
        self.assertEqual(results[0].score, 1.0 / 61)
        self.assertEqual(results[1].memory_id, robot["memory_id"])
        self.assertEqual(results[1].score, 0.7 / 61)

    def test_invalid_hybrid_input(self):
        hybrid = HybridMemoryRetriever(
            self.store, self.embedding, self.index
        )
        with self.assertRaises(ValueError):
            hybrid.search_memories("", self.owner_id)
        with self.assertRaises(ValueError):
            hybrid.search_memories("abc", "")
        with self.assertRaises(ValueError):
            hybrid.search_memories("abc", self.owner_id, top_k=0)


if __name__ == "__main__":
    unittest.main(verbosity=2)

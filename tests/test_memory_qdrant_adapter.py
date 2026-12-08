import os
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.memory.qdrant_adapter import QdrantVectorIndexAdapter
from core.memory.vector_outbox import (
    PermanentSyncError,
    VectorPointMissingError,
)
from tests.memory_vector_test_support import KeywordEmbeddingService

try:
    import qdrant_client  # noqa: F401
    HAS_QDRANT = True
except Exception:
    HAS_QDRANT = False

HTTP_QDRANT_URL = os.environ.get("TIANBAO_TEST_QDRANT_URL", "").strip()


def make_memory(
    memory_id=1,
    *,
    owner_id="zaizai",
    content="仔仔喜欢吃草莓蛋糕",
    status="active",
    scope="private",
    content_version=1,
):
    now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    return {
        "memory_id": memory_id,
        "owner_id": owner_id,
        "type": "preference",
        "content": content,
        "scope": scope,
        "status": status,
        "importance": 0.7,
        "confirmed_core": False,
        "reinforcement_count": 0,
        "strength_at_last_reinforcement": 0.7,
        "created_at": now,
        "updated_at": now,
        "last_reinforced_at": now,
        "source_message_id": f"test_{memory_id}",
        "content_version": content_version,
    }


class QdrantAdapterConfigTests(unittest.TestCase):
    def test_from_env_http_url_wins_over_local_path(self):
        embedding = KeywordEmbeddingService()
        env = {
            "TIANBAO_QDRANT_URL": "http://127.0.0.1:6333",
            "TIANBAO_QDRANT_LOCAL_PATH": "/tmp/leftover-qdrant",
        }
        with patch.dict(os.environ, env, clear=False), patch.object(
            QdrantVectorIndexAdapter, "from_url", return_value="http"
        ) as from_url, patch.object(
            QdrantVectorIndexAdapter, "from_local", return_value="local"
        ) as from_local:
            result = QdrantVectorIndexAdapter.from_env(embedding)
        self.assertEqual(result, "http")
        self.assertTrue(from_url.called)
        self.assertFalse(from_local.called)

    def test_from_env_explicit_local_mode_ignores_url(self):
        embedding = KeywordEmbeddingService()
        env = {
            "TIANBAO_QDRANT_MODE": "local",
            "TIANBAO_QDRANT_URL": "http://127.0.0.1:6333",
            "TIANBAO_QDRANT_LOCAL_PATH": "/tmp/explicit-local",
        }
        with patch.dict(os.environ, env, clear=False), patch.object(
            QdrantVectorIndexAdapter, "from_url", return_value="http"
        ) as from_url, patch.object(
            QdrantVectorIndexAdapter, "from_local", return_value="local"
        ) as from_local:
            result = QdrantVectorIndexAdapter.from_env(embedding)
        self.assertEqual(result, "local")
        self.assertFalse(from_url.called)
        self.assertTrue(from_local.called)


@unittest.skipUnless(HAS_QDRANT, "qdrant-client not installed in this interpreter")
class QdrantVectorIndexAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.embedding = KeywordEmbeddingService()
        self.adapter = QdrantVectorIndexAdapter.from_local(
            Path(self.temp_dir.name) / "qdrant",
            self.embedding,
            collection_name="test_memories",
        )
        self.addCleanup(self.adapter.close)

    def record(self, memory_id):
        return self.adapter._retrieve_point(memory_id, with_vectors=True)

    def test_collection_and_health(self):
        self.assertEqual(self.adapter.vector_size, 16)
        self.assertEqual(self.adapter.count(), 0)
        health = self.adapter.health()
        self.assertEqual(health["collection"], "test_memories")
        self.assertEqual(health["vector_size"], 16)
        self.assertEqual(health["points_count"], 0)

    def test_upsert_payload_has_metadata_but_not_content(self):
        memory = make_memory()
        self.adapter.upsert(memory)

        record = self.record(memory["memory_id"])
        self.assertIsNotNone(record)
        payload = record.payload
        self.assertEqual(payload["memory_id"], 1)
        self.assertEqual(payload["owner_id"], "zaizai")
        self.assertEqual(payload["status"], "active")
        self.assertEqual(payload["scope"], "private")
        self.assertEqual(payload["content_version"], 1)
        self.assertNotIn("content", payload)
        self.assertEqual(len(record.vector), 16)
        self.assertEqual(self.adapter.count(), 1)

    def test_same_content_version_reuses_vector(self):
        memory = make_memory()
        self.adapter.upsert(memory)
        self.assertEqual(len(self.embedding.document_calls), 1)
        first_vector = list(self.record(memory["memory_id"]).vector)

        self.adapter.upsert(memory)
        self.assertEqual(len(self.embedding.document_calls), 1)
        second_vector = list(self.record(memory["memory_id"]).vector)
        self.assertEqual(first_vector, second_vector)

    def test_content_version_change_regenerates_embedding(self):
        first = make_memory(content="仔仔喜欢吃草莓蛋糕")
        self.adapter.upsert(first)
        self.assertEqual(len(self.embedding.document_calls), 1)
        first_vector = list(self.record(first["memory_id"]).vector)

        second = make_memory(
            content="仔仔昨天修好了机器人",
            content_version=2,
        )
        self.adapter.upsert(second)
        self.assertEqual(len(self.embedding.document_calls), 2)
        record = self.record(second["memory_id"])
        self.assertEqual(record.payload["content_version"], 2)
        self.assertNotEqual(list(record.vector), first_vector)

    def test_update_payload_does_not_embed_and_updates_status(self):
        memory = make_memory()
        self.adapter.upsert(memory)
        calls = len(self.embedding.document_calls)

        memory["status"] = "archived"
        memory["updated_at"] = datetime.now(timezone.utc).isoformat(
            timespec="microseconds"
        )
        self.adapter.update_payload(memory)

        self.assertEqual(len(self.embedding.document_calls), calls)
        record = self.record(memory["memory_id"])
        self.assertEqual(record.payload["status"], "archived")

    def test_update_payload_missing_or_stale_point(self):
        with self.assertRaises(VectorPointMissingError):
            self.adapter.update_payload(make_memory(memory_id=99))

        memory = make_memory()
        self.adapter.upsert(memory)
        stale = dict(memory)
        stale["content_version"] = 2
        with self.assertRaises(VectorPointMissingError):
            self.adapter.update_payload(stale)

    def test_delete_is_idempotent(self):
        memory = make_memory()
        self.adapter.upsert(memory)
        self.adapter.delete(memory["memory_id"])
        self.assertEqual(self.adapter.count(), 0)
        self.adapter.delete(memory["memory_id"])
        self.assertEqual(self.adapter.count(), 0)

    def test_search_enforces_owner_status_scope_filters(self):
        cake = make_memory(memory_id=1, content="仔仔喜欢吃草莓蛋糕")
        shared = make_memory(
            memory_id=2,
            content="仔仔喜欢甜点",
            scope="shared",
        )
        archived = make_memory(memory_id=3, content="仔仔喜欢甜点")
        other = make_memory(
            memory_id=4,
            owner_id="zhuzhu",
            content="猪猪喜欢喝热牛奶",
        )
        self.adapter.upsert(cake)
        self.adapter.upsert(shared)
        self.adapter.upsert(archived)
        archived["status"] = "archived"
        self.adapter.update_payload(archived)
        self.adapter.upsert(other)

        query = self.embedding.embed_query("仔仔喜欢什么甜点？")
        hits = self.adapter.search(
            query,
            owner_id="zaizai",
            allowed_statuses=("active",),
            allowed_scopes=("private", "shared"),
            limit=10,
        )
        ids = {hit["memory_id"] for hit in hits}
        self.assertEqual(ids, {cake["memory_id"], shared["memory_id"]})
        self.assertTrue(all(hit["payload"]["owner_id"] == "zaizai" for hit in hits))
        self.assertTrue(all(hit["payload"]["status"] == "active" for hit in hits))

        private_hits = self.adapter.search(
            query,
            owner_id="zaizai",
            allowed_statuses=("active",),
            allowed_scopes=("private",),
            limit=10,
        )
        self.assertEqual({hit["memory_id"] for hit in private_hits}, {cake["memory_id"]})

    def test_owner_mismatch_is_not_overwritten(self):
        memory = make_memory(owner_id="zaizai")
        self.adapter.upsert(memory)
        intruder = make_memory(owner_id="zhuzhu", content="猪猪喜欢喝热牛奶")

        with self.assertRaises(PermanentSyncError):
            self.adapter.upsert(intruder)

        record = self.record(memory["memory_id"])
        self.assertEqual(record.payload["owner_id"], "zaizai")


@unittest.skipUnless(
    HAS_QDRANT and HTTP_QDRANT_URL,
    "set TIANBAO_TEST_QDRANT_URL to a real Qdrant HTTP server",
)
class QdrantHTTPAdapterTests(unittest.TestCase):
    """Real HTTP transport test; skipped unless a server is provided."""

    def setUp(self):
        self.embedding = KeywordEmbeddingService()
        self.collection = f"tianbao_http_test_{uuid.uuid4().hex[:10]}"
        self.adapter = QdrantVectorIndexAdapter.from_url(
            HTTP_QDRANT_URL,
            self.embedding,
            collection_name=self.collection,
            api_key=os.environ.get("TIANBAO_TEST_QDRANT_API_KEY"),
        )

        def cleanup():
            try:
                self.adapter.client.delete_collection(self.collection)
            except Exception:
                pass
            self.adapter.close()

        self.addCleanup(cleanup)

    def test_http_roundtrip_owner_filter_and_delete(self):
        cake = make_memory(memory_id=1, content="仔仔喜欢吃草莓蛋糕")
        milk = make_memory(
            memory_id=2,
            owner_id="zhuzhu",
            content="猪猪喜欢喝热牛奶",
        )
        self.adapter.upsert(cake)
        self.adapter.upsert(milk)
        self.assertEqual(self.adapter.count(), 2)

        query = self.embedding.embed_query("仔仔喜欢什么甜点？")
        hits = self.adapter.search(
            query,
            owner_id="zaizai",
            allowed_statuses=("active",),
            allowed_scopes=("private", "shared"),
            limit=5,
        )
        self.assertEqual({hit["memory_id"] for hit in hits}, {1})
        self.assertEqual(hits[0]["payload"]["owner_id"], "zaizai")
        self.assertNotIn("content", hits[0]["payload"])

        cake["status"] = "archived"
        self.adapter.update_payload(cake)
        hits = self.adapter.search(
            query,
            owner_id="zaizai",
            allowed_statuses=("active",),
            allowed_scopes=("private", "shared"),
            limit=5,
        )
        self.assertEqual(hits, [])

        self.adapter.delete(cake["memory_id"])
        self.adapter.delete(cake["memory_id"])
        self.assertEqual(self.adapter.count(), 1)

    def test_http_health(self):
        health = self.adapter.health()
        self.assertEqual(health["collection"], self.collection)
        self.assertEqual(health["vector_size"], 16)
        self.assertEqual(health["points_count"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)

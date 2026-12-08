import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.memory.memory_store import MemoryStore
from core.memory.vector_preflight import run_preflight
from core.memory.vector_runtime import (
    VectorMemoryConfig,
    VectorMemoryConfigError,
    VectorMemoryRuntime,
    outbox_status_counts,
)
from tests.memory_vector_test_support import KeywordEmbeddingService


class FakeAdapter:
    def __init__(self):
        self.upserts = []
        self.updates = []
        self.deletes = []
        self.closed = False

    def upsert(self, memory):
        self.upserts.append(dict(memory))

    def update_payload(self, memory):
        self.updates.append(dict(memory))

    def delete(self, memory_id):
        self.deletes.append(memory_id)

    def health(self):
        return {"status": "fake-green", "points_count": len(self.upserts)}

    def close(self):
        self.closed = True


class VectorMemoryConfigTests(unittest.TestCase):
    def test_auto_mode_prefers_http_url(self):
        env = {
            "TIANBAO_QDRANT_URL": "http://127.0.0.1:6333",
            "TIANBAO_QDRANT_LOCAL_PATH": "/tmp/leftover-local",
            "TIANBAO_QDRANT_API_KEY": "secret-token",
        }
        with patch.dict(os.environ, env, clear=True):
            config = VectorMemoryConfig.from_env()
        self.assertEqual(config.resolved_qdrant_mode, "http")
        self.assertTrue(config.uses_remote_qdrant)
        summary = config.safe_summary()
        self.assertTrue(summary["qdrant_api_key_configured"])
        self.assertNotIn("secret-token", str(summary))

    def test_explicit_local_mode_ignores_remote_url(self):
        config = VectorMemoryConfig.from_env(
            qdrant_mode="local",
            qdrant_url="http://127.0.0.1:6333",
            qdrant_local_path="/tmp/local",
        )
        self.assertEqual(config.resolved_qdrant_mode, "local")
        self.assertFalse(config.uses_remote_qdrant)

    def test_http_requires_url_and_validates_worker_budget(self):
        with self.assertRaises(VectorMemoryConfigError):
            VectorMemoryConfig(qdrant_mode="http", qdrant_url="")
        with self.assertRaises(VectorMemoryConfigError):
            VectorMemoryConfig(
                lease_seconds=10,
                heartbeat_interval_seconds=10,
            )
        with self.assertRaises(VectorMemoryConfigError):
            VectorMemoryConfig(qdrant_mode="bogus")
        with self.assertRaises(VectorMemoryConfigError):
            VectorMemoryConfig(
                qdrant_mode="http",
                qdrant_url="127.0.0.1:6333",
            )

    def test_url_is_sanitized_in_summary(self):
        config = VectorMemoryConfig(
            qdrant_mode="http",
            qdrant_url="http://user:password@example.test:6333/prefix?token=x",
        )
        summary = config.safe_summary()
        self.assertNotIn("password", str(summary))
        self.assertNotIn("token=x", str(summary))
        self.assertIn("example.test", summary["qdrant_url"])

    def test_with_overrides_drops_none(self):
        config = VectorMemoryConfig()
        changed = config.with_overrides(worker_batch_size=None, max_attempts=7)
        self.assertEqual(changed.max_attempts, 7)
        self.assertEqual(changed.worker_batch_size, config.worker_batch_size)


class VectorMemoryRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.db_path = Path(self.temp_dir.name) / "memory.db"
        self.store = MemoryStore(self.db_path)
        self.addCleanup(self.store.close)
        self.embedding = KeywordEmbeddingService()
        self.adapter = FakeAdapter()
        self.config = VectorMemoryConfig(db_path=str(self.db_path))
        self.runtime = VectorMemoryRuntime(
            self.config,
            store=self.store,
            embedding=self.embedding,
            adapter=self.adapter,
        )

    def test_runtime_composes_worker_and_health(self):
        memory = self.store.add_memory(
            owner_id="zaizai",
            type="preference",
            content="仔仔喜欢吃草莓蛋糕",
            source_message_id="runtime_1",
            importance=0.7,
            status="active",
        )
        self.runtime.start()
        result = self.runtime.run_once()
        self.assertEqual(result.completed, 1)
        self.assertEqual(len(self.adapter.upserts), 1)
        self.assertEqual(
            self.adapter.upserts[0]["memory_id"], memory["memory_id"]
        )
        health = self.runtime.health()
        self.assertEqual(health["outbox"]["completed"], 1)
        self.assertEqual(health["qdrant"]["status"], "fake-green")
        self.assertEqual(
            health["config"]["qdrant_mode"], "local"
        )
        self.runtime.close()
        self.assertFalse(self.adapter.closed)

    def test_outbox_status_counts(self):
        self.store.add_memory(
            owner_id="zaizai",
            type="fact",
            content="测试状态",
            source_message_id="runtime_2",
            importance=0.6,
            status="active",
        )
        counts = outbox_status_counts(self.store)
        self.assertEqual(counts["pending"], 1)
        self.assertEqual(counts["total"], 1)


class VectorPreflightTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)

    def _model_dir(self):
        model = self.root / "model"
        model.mkdir()
        (model / "config.json").write_text("{}", encoding="utf-8")
        (model / "model.safetensors").write_bytes(b"stub")
        return model

    def test_local_preflight_is_content_free(self):
        model = self._model_dir()
        db = self.root / "memory.db"
        store = MemoryStore(db)
        store.close()
        config = VectorMemoryConfig(
            db_path=str(db),
            qdrant_mode="local",
            qdrant_local_path=str(self.root / "qdrant"),
            embedding_model=str(model),
            embedding_local_only=True,
        )
        with patch(
            "core.memory.vector_preflight.importlib.util.find_spec",
            return_value=object(),
        ):
            report = run_preflight(config)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["critical_failures"], [])
        self.assertFalse(any(name == "content" for name in report["config"]))

    def test_http_preflight_uses_read_only_client(self):
        model = self._model_dir()

        class FakeClient:
            def get_collections(self):
                return SimpleNamespace(
                    collections=[SimpleNamespace(name="tianbao_memories")]
                )

            def count(self, collection_name, exact=True):
                return SimpleNamespace(count=3)

            def close(self):
                pass

        config = VectorMemoryConfig(
            db_path=str(self.root / "missing.db"),
            qdrant_mode="http",
            qdrant_url="http://127.0.0.1:6333",
            embedding_model=str(model),
            embedding_local_only=True,
        )
        with patch(
            "core.memory.vector_preflight.importlib.util.find_spec",
            return_value=object(),
        ):
            report = run_preflight(
                config,
                qdrant_client_factory=lambda **kwargs: FakeClient(),
            )
        self.assertTrue(report["ok"], report)
        qdrant_check = next(
            check for check in report["checks"] if check["name"] == "qdrant"
        )
        self.assertIn("exists=True", qdrant_check["detail"])
        self.assertIn("points=3", qdrant_check["detail"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

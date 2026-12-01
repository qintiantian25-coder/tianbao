import importlib.util
import math
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.memory.embedding_service import (
    DEFAULT_QUERY_INSTRUCTION,
    Qwen3EmbeddingService,
)

HAS_TORCH = (
    importlib.util.find_spec("torch") is not None
    and importlib.util.find_spec("transformers") is not None
)
RUN_REAL = os.environ.get("TIANBAO_RUN_REAL_EMBEDDING_TESTS") == "1"


class Qwen3EmbeddingConfigTests(unittest.TestCase):
    def test_lazy_configuration_and_info(self):
        service = Qwen3EmbeddingService(
            model_name_or_path="/tmp/not-loaded-model",
            device="cpu",
            batch_size=2,
            max_length=128,
        )
        self.assertFalse(service.is_loaded)
        info = service.info()
        self.assertEqual(info["dimension"], 0)
        self.assertEqual(info["device"], "cpu")
        self.assertEqual(info["max_length"], 128)
        self.assertEqual(info["query_instruction"], DEFAULT_QUERY_INSTRUCTION)

    def test_invalid_configuration(self):
        with self.assertRaises(ValueError):
            Qwen3EmbeddingService("")
        with self.assertRaises(ValueError):
            Qwen3EmbeddingService("x", batch_size=0)
        with self.assertRaises(ValueError):
            Qwen3EmbeddingService("x", max_length=2)
        with self.assertRaises(ValueError):
            Qwen3EmbeddingService("x", dtype="int8")
        with self.assertRaises(TypeError):
            Qwen3EmbeddingService("x", device=None)

    def test_from_env(self):
        env = {
            "TIANBAO_EMBEDDING_MODEL": "/models/qwen-test",
            "TIANBAO_EMBEDDING_DEVICE": "cuda:0",
            "TIANBAO_EMBEDDING_MAX_LENGTH": "256",
            "TIANBAO_EMBEDDING_BATCH_SIZE": "4",
            "TIANBAO_EMBEDDING_DTYPE": "float16",
            "TIANBAO_EMBEDDING_LOCAL_ONLY": "1",
            "TIANBAO_EMBEDDING_QUERY_INSTRUCTION": "test instruction",
        }
        with patch.dict(os.environ, env, clear=False):
            service = Qwen3EmbeddingService.from_env()

        self.assertEqual(service.model_name_or_path, "/models/qwen-test")
        self.assertEqual(service.device, "cuda:0")
        self.assertEqual(service.max_length, 256)
        self.assertEqual(service.batch_size, 4)
        self.assertEqual(service.dtype, "float16")
        self.assertTrue(service.local_files_only)
        self.assertEqual(service.query_instruction, "test instruction")


@unittest.skipUnless(
    RUN_REAL and HAS_TORCH,
    "set TIANBAO_RUN_REAL_EMBEDDING_TESTS=1 with torch/transformers installed",
)
class RealQwen3EmbeddingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        model = os.environ.get(
            "TIANBAO_EMBEDDING_MODEL",
            "Qwen/Qwen3-Embedding-0.6B",
        )
        device = os.environ.get("TIANBAO_EMBEDDING_DEVICE", "cpu")
        local_only = os.environ.get("TIANBAO_EMBEDDING_LOCAL_ONLY", "1") == "1"
        cls.service = Qwen3EmbeddingService(
            model,
            device=device,
            max_length=512,
            batch_size=4,
            local_files_only=local_only,
        )
        cls.service.load()
        print("\nREAL_EMBEDDING_INFO", cls.service.info())

    @classmethod
    def tearDownClass(cls):
        cls.service.unload()

    @staticmethod
    def cosine(left, right):
        return sum(a * b for a, b in zip(left, right))

    def test_dimension_and_normalization(self):
        info = self.service.info()
        self.assertEqual(info["dimension"], 1024)
        vector = self.service.embed_query("仔仔喜欢什么甜点？")
        self.assertEqual(len(vector), 1024)
        norm = math.sqrt(sum(value * value for value in vector))
        self.assertAlmostEqual(norm, 1.0, places=4)

    def test_chinese_semantic_similarity(self):
        texts = [
            "主人喜欢吃草莓蛋糕",
            "主人喜欢甜点",
            "主人昨天修好了机器人",
            "今天的天气很好",
        ]
        embeddings = self.service.embed_documents(texts)
        related = self.cosine(embeddings[0], embeddings[1])
        robot = self.cosine(embeddings[0], embeddings[2])
        weather = self.cosine(embeddings[0], embeddings[3])
        self.assertGreater(related, robot)
        self.assertGreater(related, weather)

    def test_query_prefers_matching_memory(self):
        documents = [
            "仔仔喜欢吃草莓蛋糕",
            "猪猪喜欢喝热牛奶",
        ]
        vectors = self.service.embed_documents(documents)
        query = self.service.embed_query("仔仔喜欢什么甜点？")
        cake_score = self.cosine(query, vectors[0])
        milk_score = self.cosine(query, vectors[1])
        self.assertGreater(cake_score, milk_score)


if __name__ == "__main__":
    unittest.main(verbosity=2)

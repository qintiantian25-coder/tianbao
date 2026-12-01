#!/usr/bin/env python3
"""End-to-end smoke test for TianBao semantic memory.

By default this creates a temporary SQLite DB and temporary Qdrant Local
storage, adds two owners, runs the real outbox worker, and performs a Chinese
semantic + hybrid query.  It does not touch the production memory DB unless
explicit paths are supplied.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import uuid
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from core.memory.embedding_service import (  # noqa: E402
    DEFAULT_MODEL_NAME,
    Qwen3EmbeddingService,
)
from core.memory.hybrid_retriever import HybridMemoryRetriever  # noqa: E402
from core.memory.memory_retriever import MemoryRetriever  # noqa: E402
from core.memory.memory_store import MemoryStore  # noqa: E402
from core.memory.outbox_worker import VectorOutboxWorker  # noqa: E402
from core.memory.qdrant_adapter import QdrantVectorIndexAdapter  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="TianBao vector memory smoke test")
    parser.add_argument(
        "--model",
        default=os.environ.get("TIANBAO_EMBEDDING_MODEL", DEFAULT_MODEL_NAME),
    )
    parser.add_argument(
        "--device",
        default=os.environ.get("TIANBAO_EMBEDDING_DEVICE", "cpu"),
    )
    parser.add_argument(
        "--allow-model-download",
        action="store_true",
        default=os.environ.get("TIANBAO_EMBEDDING_LOCAL_ONLY", "0") != "1",
    )
    parser.add_argument("--db", default="", help="optional persistent SQLite path")
    parser.add_argument(
        "--qdrant-path", default="", help="optional persistent Qdrant Local path"
    )
    parser.add_argument("--collection", default="tianbao_smoke_memories")
    parser.add_argument("--query", default="仔仔喜欢什么甜点？")
    parser.add_argument("--top-k", type=int, default=3)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    with tempfile.TemporaryDirectory(prefix="tianbao_vector_smoke_") as tmp:
        db_path = Path(args.db).expanduser() if args.db else Path(tmp) / "memory.db"
        qdrant_path = (
            Path(args.qdrant_path).expanduser()
            if args.qdrant_path
            else Path(tmp) / "qdrant"
        )
        db_path.parent.mkdir(parents=True, exist_ok=True)
        qdrant_path.mkdir(parents=True, exist_ok=True)
        print("db_path", db_path)
        print("qdrant_path", qdrant_path)

        store = MemoryStore(db_path)
        embedding = Qwen3EmbeddingService.from_env(
            model_name_or_path=args.model,
            device=args.device,
            max_length=512,
            batch_size=4,
            local_files_only=not args.allow_model_download,
        )
        embedding.load()
        print("embedding", json.dumps(embedding.info(), ensure_ascii=False))
        adapter = QdrantVectorIndexAdapter.from_local(
            qdrant_path,
            embedding,
            collection_name=args.collection,
        )
        try:
            suffix = uuid.uuid4().hex[:8]
            memories = [
                store.add_memory(
                    owner_id="zaizai",
                    type="preference",
                    content="仔仔喜欢吃草莓蛋糕",
                    source_message_id=f"smoke_cake_{suffix}",
                    importance=0.8,
                    status="active",
                ),
                store.add_memory(
                    owner_id="zaizai",
                    type="event",
                    content="仔仔昨天修好了机器人",
                    source_message_id=f"smoke_robot_{suffix}",
                    importance=0.5,
                    status="active",
                ),
                store.add_memory(
                    owner_id="zhuzhu",
                    type="preference",
                    content="猪猪喜欢喝热牛奶",
                    source_message_id=f"smoke_milk_{suffix}",
                    importance=0.8,
                    status="active",
                ),
            ]
            worker = VectorOutboxWorker(
                store,
                adapter,
                batch_size=20,
                lease_seconds=30,
                heartbeat_interval_seconds=10,
                max_attempts=5,
            )
            result = worker.run_until_idle(max_batches=20)
            print("worker", json.dumps(result.as_dict(), ensure_ascii=False))
            print("qdrant", json.dumps(adapter.health(), ensure_ascii=False))

            retriever = MemoryRetriever(store, embedding, adapter)
            semantic = retriever.search_memories(
                args.query, "zaizai", top_k=args.top_k
            )
            print(
                "semantic",
                json.dumps(
                    [item.as_dict() for item in semantic],
                    ensure_ascii=False,
                    indent=2,
                ),
            )
            other = retriever.search_memories(
                args.query, "zhuzhu", top_k=args.top_k
            )
            print(
                "other_owner",
                json.dumps(
                    [item.as_dict() for item in other],
                    ensure_ascii=False,
                    indent=2,
                ),
            )

            hybrid = HybridMemoryRetriever(store, embedding, adapter)
            fused = hybrid.search_memories(
                args.query, "zaizai", top_k=args.top_k
            )
            print(
                "hybrid",
                json.dumps(
                    [item.as_dict() for item in fused],
                    ensure_ascii=False,
                    indent=2,
                ),
            )

            assert semantic, "semantic retrieval returned no result"
            assert semantic[0].memory_id == memories[0]["memory_id"]
            assert "猪猪喜欢喝热牛奶" not in [
                item.memory["content"] for item in semantic
            ]
            assert "仔仔喜欢吃草莓蛋糕" not in [
                item.memory["content"] for item in other
            ]
            print("SMOKE_OK")
            return 0
        finally:
            adapter.close()
            embedding.unload()
            store.close()


if __name__ == "__main__":
    raise SystemExit(main())

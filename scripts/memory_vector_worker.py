#!/usr/bin/env python3
"""Run the TianBao transactional-outbox vector worker.

This is a process runner, not an HTTP service.  It reads the authoritative
SQLite memory DB, embeds changed memories locally, and syncs Qdrant.  It never
starts or stops MiniCPM/TTS.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from core.memory.embedding_service import (  # noqa: E402
    DEFAULT_BATCH_SIZE,
    DEFAULT_MAX_LENGTH,
    DEFAULT_MODEL_NAME,
    Qwen3EmbeddingService,
)
from core.memory.memory_store import (  # noqa: E402
    DEFAULT_DB_PATH,
    MemoryStore,
)
from core.memory.outbox_worker import VectorOutboxWorker  # noqa: E402
from core.memory.qdrant_adapter import (  # noqa: E402
    DEFAULT_COLLECTION_NAME,
    DEFAULT_LOCAL_PATH,
    QdrantVectorIndexAdapter,
)


def env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sync TianBao SQLite memories to a local/remote Qdrant index."
    )
    parser.add_argument(
        "--db",
        default=os.environ.get("TIANBAO_MEMORY_DB", str(DEFAULT_DB_PATH)),
        help="SQLite memory database path",
    )
    parser.add_argument(
        "--qdrant-local-path",
        default=os.environ.get("TIANBAO_QDRANT_LOCAL_PATH", ""),
        help="Qdrant Local storage path; ignored when --qdrant-url is set",
    )
    parser.add_argument(
        "--qdrant-url",
        default=os.environ.get("TIANBAO_QDRANT_URL", ""),
        help="Remote Qdrant HTTP URL",
    )
    parser.add_argument(
        "--collection",
        default=os.environ.get(
            "TIANBAO_QDRANT_COLLECTION", DEFAULT_COLLECTION_NAME
        ),
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("TIANBAO_EMBEDDING_MODEL", DEFAULT_MODEL_NAME),
    )
    parser.add_argument(
        "--device",
        default=os.environ.get("TIANBAO_EMBEDDING_DEVICE", "cpu"),
    )
    parser.add_argument(
        "--max-length",
        type=int,
        default=int(
            os.environ.get("TIANBAO_EMBEDDING_MAX_LENGTH", DEFAULT_MAX_LENGTH)
        ),
    )
    parser.add_argument(
        "--embedding-batch-size",
        type=int,
        default=int(
            os.environ.get("TIANBAO_EMBEDDING_BATCH_SIZE", DEFAULT_BATCH_SIZE)
        ),
    )
    parser.add_argument(
        "--allow-model-download",
        action="store_true",
        default=not env_bool("TIANBAO_EMBEDDING_LOCAL_ONLY", False),
        help="allow Hugging Face download when the model is not cached",
    )
    parser.add_argument("--once", action="store_true", help="run one finite batch")
    parser.add_argument(
        "--max-batches",
        type=int,
        default=0,
        help="stop after N batches; 0 means run until SIGINT/SIGTERM",
    )
    parser.add_argument("--poll-interval", type=float, default=1.0)
    parser.add_argument("--batch-size", type=int, default=20)
    parser.add_argument("--lease-seconds", type=float, default=60.0)
    parser.add_argument("--heartbeat-interval", type=float, default=20.0)
    parser.add_argument("--max-attempts", type=int, default=5)
    parser.add_argument("--retry-base-seconds", type=float, default=2.0)
    parser.add_argument("--retry-max-seconds", type=float, default=300.0)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.max_batches < 0:
        print("--max-batches must be >= 0", file=sys.stderr)
        return 2
    if args.poll_interval <= 0:
        print("--poll-interval must be > 0", file=sys.stderr)
        return 2

    store = MemoryStore(args.db)
    embedding = Qwen3EmbeddingService.from_env(
        model_name_or_path=args.model,
        device=args.device,
        max_length=args.max_length,
        batch_size=args.embedding_batch_size,
        local_files_only=not args.allow_model_download,
    )
    embedding.load()
    print("embedding", json.dumps(embedding.info(), ensure_ascii=False))

    qdrant_url = args.qdrant_url.strip()
    local_path = args.qdrant_local_path.strip()
    if qdrant_url:
        adapter = QdrantVectorIndexAdapter.from_url(
            qdrant_url,
            embedding,
            args.collection,
            api_key=os.environ.get("TIANBAO_QDRANT_API_KEY"),
        )
    else:
        adapter = QdrantVectorIndexAdapter.from_local(
            Path(local_path) if local_path else DEFAULT_LOCAL_PATH,
            embedding,
            args.collection,
        )

    stop_requested = threading.Event()
    worker = VectorOutboxWorker(
        store,
        adapter,
        batch_size=args.batch_size,
        lease_seconds=args.lease_seconds,
        heartbeat_interval_seconds=args.heartbeat_interval,
        max_attempts=args.max_attempts,
        retry_base_seconds=args.retry_base_seconds,
        retry_max_seconds=args.retry_max_seconds,
    )

    def handle_stop(signum, frame):
        stop_requested.set()
        worker.stop()

    signal.signal(signal.SIGINT, handle_stop)
    signal.signal(signal.SIGTERM, handle_stop)

    try:
        print("qdrant_health", json.dumps(adapter.health(), ensure_ascii=False))
        batches = 0
        while not stop_requested.is_set():
            result = worker.run_once()
            print("batch", json.dumps(result.as_dict(), ensure_ascii=False), flush=True)
            batches += 1
            if args.once:
                break
            if args.max_batches and batches >= args.max_batches:
                break
            if result.claimed == 0:
                stop_requested.wait(args.poll_interval)
        return 0
    finally:
        worker.stop()
        adapter.close()
        embedding.unload()
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())

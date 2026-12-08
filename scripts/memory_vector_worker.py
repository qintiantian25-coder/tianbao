#!/usr/bin/env python3
"""Run the TianBao transactional-outbox vector worker.

Configuration comes from ``VectorMemoryConfig`` / TIANBAO_* environment
variables; CLI flags are optional overrides.  This process never starts or
stops MiniCPM/TTS.
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from core.memory.vector_runtime import (  # noqa: E402
    VectorMemoryConfig,
    VectorMemoryRuntime,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sync TianBao SQLite memories to a local/remote Qdrant index."
    )
    parser.add_argument("--db", default=None, help="SQLite memory database path")
    parser.add_argument(
        "--qdrant-mode",
        choices=("auto", "local", "http"),
        default=None,
        help="Qdrant mode; defaults to TIANBAO_QDRANT_MODE or auto",
    )
    parser.add_argument(
        "--qdrant-local-path",
        default=None,
        help="Qdrant Local storage path",
    )
    parser.add_argument("--qdrant-url", default=None, help="Remote Qdrant HTTP URL")
    parser.add_argument("--collection", default=None, help="Qdrant collection name")
    parser.add_argument("--model", default=None, help="Embedding model path/ID")
    parser.add_argument("--device", default=None, help="cpu / cuda:0 / auto")
    parser.add_argument("--max-length", type=int, default=None)
    parser.add_argument("--embedding-batch-size", type=int, default=None)

    download_group = parser.add_mutually_exclusive_group()
    download_group.add_argument(
        "--allow-model-download",
        action="store_true",
        default=None,
        help="allow Hugging Face download if the model is not cached",
    )
    download_group.add_argument(
        "--local-model-only",
        action="store_true",
        default=None,
        help="refuse any Hugging Face network access",
    )

    parser.add_argument("--once", action="store_true", help="run one finite batch")
    parser.add_argument(
        "--max-batches",
        type=int,
        default=None,
        help="stop after N batches; omit to run until SIGINT/SIGTERM",
    )
    parser.add_argument("--poll-interval", type=float, default=None)
    parser.add_argument("--batch-size", type=int, default=None)
    parser.add_argument("--lease-seconds", type=float, default=None)
    parser.add_argument("--heartbeat-interval", type=float, default=None)
    parser.add_argument("--lock-retry-delay", type=float, default=None)
    parser.add_argument("--max-attempts", type=int, default=None)
    parser.add_argument("--retry-base-seconds", type=float, default=None)
    parser.add_argument("--retry-max-seconds", type=float, default=None)
    return parser


def config_from_args(args: argparse.Namespace) -> VectorMemoryConfig:
    base = VectorMemoryConfig.from_env()
    mode = args.qdrant_mode
    if mode is None:
        if args.qdrant_url:
            mode = "http"
        elif args.qdrant_local_path:
            mode = "local"
    overrides = {
        "db_path": args.db,
        "qdrant_mode": mode,
        "qdrant_local_path": args.qdrant_local_path,
        "qdrant_url": args.qdrant_url,
        "qdrant_collection": args.collection,
        "embedding_model": args.model,
        "embedding_device": args.device,
        "embedding_max_length": args.max_length,
        "embedding_batch_size": args.embedding_batch_size,
        "worker_batch_size": args.batch_size,
        "lease_seconds": args.lease_seconds,
        "heartbeat_interval_seconds": args.heartbeat_interval,
        "lock_retry_delay_seconds": args.lock_retry_delay,
        "max_attempts": args.max_attempts,
        "retry_base_seconds": args.retry_base_seconds,
        "retry_max_seconds": args.retry_max_seconds,
        "poll_interval_seconds": args.poll_interval,
    }
    if args.allow_model_download:
        overrides["embedding_local_only"] = False
    if args.local_model_only:
        overrides["embedding_local_only"] = True
    return base.with_overrides(**overrides)


def main() -> int:
    args = build_parser().parse_args()
    if args.max_batches is not None and args.max_batches < 1:
        print("--max-batches must be >= 1 when supplied", file=sys.stderr)
        return 2
    try:
        config = config_from_args(args)
    except Exception as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2

    runtime = VectorMemoryRuntime(config)
    stop_requested = threading.Event()

    def handle_stop(signum, frame):
        stop_requested.set()
        runtime.stop()

    signal.signal(signal.SIGINT, handle_stop)
    signal.signal(signal.SIGTERM, handle_stop)

    try:
        runtime.start()
        health = runtime.health()
        print(
            "config",
            json.dumps(config.safe_summary(), ensure_ascii=False),
            flush=True,
        )
        print(
            "embedding",
            json.dumps(health.get("embedding"), ensure_ascii=False),
            flush=True,
        )
        print(
            "qdrant_health",
            json.dumps(health.get("qdrant"), ensure_ascii=False),
            flush=True,
        )
        print(
            "outbox",
            json.dumps(health.get("outbox"), ensure_ascii=False),
            flush=True,
        )

        batches = 0
        while not stop_requested.is_set():
            result = runtime.run_once()
            print(
                "batch",
                json.dumps(result.as_dict(), ensure_ascii=False),
                flush=True,
            )
            batches += 1
            if args.once:
                break
            if args.max_batches and batches >= args.max_batches:
                break
            if result.claimed == 0:
                stop_requested.wait(config.poll_interval_seconds)
        return 0
    except Exception as exc:
        # Never echo arbitrary exception messages; they may embed content.
        print(f"worker_fatal: {type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        runtime.stop()
        runtime.close()


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Read-only readiness check for the TianBao vector-memory service.

Run with the dedicated vector-memory interpreter, for example:
  /home/student_server/.venvs/tianbao-memory/bin/python \
    scripts/memory_vector_preflight.py
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from core.memory.vector_preflight import run_preflight  # noqa: E402
from core.memory.vector_runtime import VectorMemoryConfig  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Vector-memory readiness check")
    parser.add_argument("--db", default=None)
    parser.add_argument(
        "--qdrant-mode", choices=("auto", "local", "http"), default=None
    )
    parser.add_argument("--qdrant-local-path", default=None)
    parser.add_argument("--qdrant-url", default=None)
    parser.add_argument("--collection", default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--device", default=None)
    parser.add_argument("--skip-qdrant", action="store_true")
    parser.add_argument("--qdrant-timeout", type=float, default=5.0)
    return parser


def config_from_args(args: argparse.Namespace) -> VectorMemoryConfig:
    base = VectorMemoryConfig.from_env()
    mode = args.qdrant_mode
    if mode is None:
        if args.qdrant_url:
            mode = "http"
        elif args.qdrant_local_path:
            mode = "local"
    return base.with_overrides(
        db_path=args.db,
        qdrant_mode=mode,
        qdrant_local_path=args.qdrant_local_path,
        qdrant_url=args.qdrant_url,
        qdrant_collection=args.collection,
        embedding_model=args.model,
        embedding_device=args.device,
    )


def main() -> int:
    args = build_parser().parse_args()
    try:
        config = config_from_args(args)
        report = run_preflight(
            config,
            check_qdrant=not args.skip_qdrant,
            qdrant_timeout=args.qdrant_timeout,
        )
    except Exception as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": type(exc).__name__,
                    "detail": str(exc),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

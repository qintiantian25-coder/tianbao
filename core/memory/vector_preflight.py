"""Read-only preflight checks for the vector-memory service.

The preflight never creates collections, migrates SQLite, loads the model or
writes memories.  It is safe to run while the service is operating, except that
Qdrant Local cannot be opened without taking its process lock, so local mode is
checked at the filesystem level only.
"""

from __future__ import annotations

import importlib.util
import os
import sqlite3
from pathlib import Path
from typing import Any, Callable, Optional

from .memory_store import SCHEMA_VERSION
from .vector_runtime import VectorMemoryConfig


def _check(
    name: str,
    ok: bool,
    *,
    severity: str = "critical",
    detail: str = "",
) -> dict[str, Any]:
    return {
        "name": name,
        "ok": bool(ok),
        "severity": severity,
        "detail": detail,
    }


def _dependency_check() -> dict[str, Any]:
    missing = [
        name
        for name in ("qdrant_client", "torch", "transformers")
        if importlib.util.find_spec(name) is None
    ]
    return _check(
        "python_dependencies",
        not missing,
        detail=(
            "missing: " + ", ".join(missing)
            if missing
            else "qdrant_client, torch, transformers available"
        ),
    )


def _model_check(config: VectorMemoryConfig) -> dict[str, Any]:
    candidate = Path(config.embedding_model).expanduser()
    if candidate.exists():
        missing = [
            name
            for name in ("config.json", "model.safetensors")
            if not (candidate / name).exists()
        ]
        return _check(
            "embedding_model",
            not missing,
            detail=(
                f"local model missing: {', '.join(missing)}"
                if missing
                else f"local model ready: {candidate}"
            ),
        )
    if config.embedding_local_only:
        return _check(
            "embedding_model",
            False,
            detail=f"local model not found: {candidate}",
        )
    return _check(
        "embedding_model",
        True,
        severity="warning",
        detail=(
            "model path not found; Hugging Face resolution/download may be "
            "required at runtime"
        ),
    )


def _nearest_existing_ancestor(path: Path) -> Optional[Path]:
    current = path
    while not current.exists():
        if current.parent == current:
            return None
        current = current.parent
    return current


def _database_check(config: VectorMemoryConfig) -> dict[str, Any]:
    if config.db_path == ":memory:":
        return _check(
            "sqlite",
            True,
            detail="in-memory database; no persistent schema to inspect",
        )
    path = Path(config.db_path).expanduser()
    if not path.exists():
        return _check(
            "sqlite",
            True,
            severity="warning",
            detail="database does not exist yet; MemoryStore will initialize it",
        )
    try:
        uri = f"{path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=3)
        conn.row_factory = sqlite3.Row
        try:
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            tables = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            required = {
                "memories",
                "memory_vector_outbox",
                "memory_vector_sync_locks",
                "memory_vector_sync_state",
            }
            missing = sorted(required - tables)
            memory_count = (
                int(conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0])
                if "memories" in tables
                else None
            )
            outbox_counts: dict[str, int] = {}
            if "memory_vector_outbox" in tables:
                for row in conn.execute(
                    "SELECT status, COUNT(*) AS count "
                    "FROM memory_vector_outbox GROUP BY status"
                ):
                    outbox_counts[row["status"]] = int(row["count"])
        finally:
            conn.close()
    except Exception as exc:
        return _check(
            "sqlite",
            False,
            detail=f"cannot inspect database: {type(exc).__name__}",
        )

    problems = []
    warnings = []
    if version > SCHEMA_VERSION:
        problems.append(
            f"database schema {version} is newer than supported {SCHEMA_VERSION}"
        )
    elif version < SCHEMA_VERSION:
        warnings.append(
            f"schema {version} will be migrated to {SCHEMA_VERSION} at startup"
        )
    elif missing:
        problems.append("missing tables: " + ", ".join(missing))

    failed = outbox_counts.get("failed", 0)
    detail = (
        f"schema={version}, memories={memory_count}, "
        f"outbox={outbox_counts or {}}"
    )
    if problems:
        return _check("sqlite", False, detail="; ".join(problems))
    if failed:
        warnings.append(f"failed_events={failed}")
    if warnings:
        return _check(
            "sqlite",
            True,
            severity="warning",
            detail=detail + "; " + "; ".join(warnings),
        )
    return _check("sqlite", True, detail=detail)


def _qdrant_check(
    config: VectorMemoryConfig,
    *,
    timeout: float,
    client_factory: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    if config.resolved_qdrant_mode == "local":
        if importlib.util.find_spec("qdrant_client") is None:
            return _check(
                "qdrant",
                False,
                detail="qdrant-client missing",
            )
        path = Path(config.qdrant_local_path).expanduser()
        if path.exists() and not path.is_dir():
            return _check(
                "qdrant",
                False,
                detail=f"local storage path is not a directory: {path}",
            )
        ancestor = _nearest_existing_ancestor(path)
        if ancestor is None:
            return _check(
                "qdrant",
                False,
                detail=f"no existing ancestor for local path: {path}",
            )
        if not os.access(ancestor, os.W_OK):
            return _check(
                "qdrant",
                False,
                detail=f"nearest existing path is not writable: {ancestor}",
            )
        return _check(
            "qdrant",
            True,
            detail=(
                "local storage path is creatable/writable; live Qdrant Local "
                "probe skipped to avoid taking its file lock"
            ),
        )

    try:
        if client_factory is None:
            from qdrant_client import QdrantClient

            client_factory = QdrantClient
        client = client_factory(
            url=config.qdrant_url,
            api_key=config.qdrant_api_key,
            timeout=timeout,
            prefer_grpc=False,
        )
        try:
            collections = client.get_collections()
            names = {
                getattr(collection, "name", "")
                for collection in collections.collections
            }
            exists = config.qdrant_collection in names
            count = None
            if exists:
                count = int(
                    client.count(
                        config.qdrant_collection, exact=True
                    ).count
                )
        finally:
            try:
                client.close()
            except Exception:
                pass
    except Exception as exc:
        return _check(
            "qdrant",
            False,
            detail=f"HTTP Qdrant unreachable: {type(exc).__name__}",
        )
    return _check(
        "qdrant",
        True,
        detail=(
            f"HTTP ready; collection={config.qdrant_collection}, "
            f"exists={exists}, points={count}"
        ),
    )


def run_preflight(
    config: VectorMemoryConfig,
    *,
    check_qdrant: bool = True,
    qdrant_timeout: float = 5.0,
    qdrant_client_factory: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """Return a content-free report; ``ok`` is false on critical failures."""

    if not isinstance(config, VectorMemoryConfig):
        raise TypeError("config must be a VectorMemoryConfig")
    checks = [
        _dependency_check(),
        _model_check(config),
        _database_check(config),
    ]
    if check_qdrant:
        checks.append(
            _qdrant_check(
                config,
                timeout=qdrant_timeout,
                client_factory=qdrant_client_factory,
            )
        )
    else:
        checks.append(
            _check(
                "qdrant",
                True,
                severity="warning",
                detail="Qdrant check skipped by caller",
            )
        )

    critical_failures = [
        check["name"]
        for check in checks
        if not check["ok"] and check["severity"] == "critical"
    ]
    warnings = [
        check["name"]
        for check in checks
        if check["severity"] == "warning"
    ]
    return {
        "ok": not critical_failures,
        "critical_failures": critical_failures,
        "warnings": warnings,
        "config": config.safe_summary(),
        "checks": checks,
    }


__all__ = ["run_preflight"]

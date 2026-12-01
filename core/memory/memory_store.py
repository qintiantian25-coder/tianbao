"""SQLite persistence layer for TianBao long-term memories.

The existing memory algorithms in ``memory_types``, ``importance`` and
``forgetting`` remain the source of truth for validation and strength
calculation.  This module only stores their results and never changes them.

Design notes
------------
* ``memory_id`` is an auto-increment integer and is the stable identifier that
  a future Qdrant index can use as its point id.
* ``content_version`` is incremented whenever ``content`` changes, so a future
  embedding worker can tell whether a vector needs regeneration.
* ``updated_at`` is the row's last mutation time and can drive incremental
  index synchronisation.
* ``scope='shared'`` does **not** bypass authentication in this phase.  Until
  a shared-memory authorization model exists, every read/write remains scoped
  by the authenticated ``owner_id`` supplied by the caller.
* All SQL values are passed as parameters; table and column names are static.
* Schema v2 adds ``memory_vector_outbox`` so every memory mutation queues
  durable vector-index work in the same SQLite transaction.
* Schema v3 adds durable per-memory sync locks and vector-index state used by
  the outbox worker to serialise adapters without holding a DB transaction.
"""

from __future__ import annotations

import math
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional

from . import forgetting, memory_types
from .vector_outbox import (
    OUTBOX_MIGRATION_STATEMENTS,
    OUTBOX_OPERATION_DELETE,
    SYNC_CONTROL_MIGRATION_STATEMENTS,
    enqueue_vector_event,
    plan_memory_event,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "memory" / "tianbao_memory.db"
SCHEMA_VERSION = 3
MAX_LIST_LIMIT = 500


def _required_schema_tables() -> tuple[str, ...]:
    # Resolve dynamically so tests can temporarily build an older schema
    # version by patching SCHEMA_VERSION.
    required = ["memories"]
    if SCHEMA_VERSION >= 2:
        required.append("memory_vector_outbox")
    if SCHEMA_VERSION >= 3:
        required.extend(
            ("memory_vector_sync_locks", "memory_vector_sync_state")
        )
    return tuple(required)


ALLOWED_SCOPES = frozenset({"private", "shared"})
ALLOWED_STATUSES = frozenset({"candidate", "active", "archived"})

_INSERT_FIELDS = frozenset({
    "owner_id",
    "type",
    "memory_type",
    "content",
    "source_message_id",
    "importance",
    "scope",
    "status",
    "confirmed_core",
    "created_at",
    "last_reinforced_at",
    "reinforcement_count",
    "strength_at_last_reinforcement",
})

_UPDATE_FIELDS = frozenset({
    "type",
    "memory_type",
    "content",
    "source_message_id",
    "importance",
    "scope",
    "status",
    "confirmed_core",
    "last_reinforced_at",
    "reinforcement_count",
    "strength_at_last_reinforcement",
})

_IMMUTABLE_FIELDS = frozenset({
    "memory_id",
    "owner_id",
    "created_at",
    "updated_at",
    "content_version",
})


class MemoryStoreError(Exception):
    """Base class for persistence errors."""


class MemoryValidationError(MemoryStoreError, ValueError):
    """The caller supplied a missing or invalid field."""


class MemoryNotFoundError(MemoryStoreError, LookupError):
    """No memory with that id belongs to the supplied owner.

    Owner mismatches deliberately look identical to a missing row so that the
    store does not reveal whether another owner's memory id exists.
    """


class MemoryConflictError(MemoryStoreError):
    """A uniqueness constraint was violated."""


class MemorySchemaError(MemoryStoreError):
    """The database schema is newer than this code or cannot be initialized."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def resolve_database_path(db_path: Any = None) -> str:
    """Resolve an explicit path, ``TIANBAO_MEMORY_DB``, or the default.

    A file-backed database is normalised to an absolute path.  ``:memory:`` is
    kept as-is for tests that explicitly want a disposable in-process DB.
    """

    if db_path is None:
        configured = os.environ.get("TIANBAO_MEMORY_DB")
        candidate: Any = Path(configured).expanduser() if configured else DEFAULT_DB_PATH
    else:
        candidate = db_path

    try:
        raw = os.fspath(candidate)
    except TypeError as exc:
        raise TypeError("db_path must be a filesystem path") from exc

    if not isinstance(raw, str):
        raise TypeError("db_path must resolve to a string path")
    raw = raw.strip()
    if not raw:
        raise ValueError("db_path must not be empty")
    if raw == ":memory:":
        return raw
    return str(Path(raw).expanduser().resolve())


def _normalize_timestamp(value: Any, field_name: str) -> str:
    """Return a canonical, timezone-aware UTC ISO-8601 string.

    Naive timestamps are rejected instead of guessed, because guessing a
    local timezone could shift when a memory becomes eligible for forgetting.
    """

    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise MemoryValidationError(
                f"{field_name} must be an ISO-8601 timestamp"
            ) from exc
    else:
        raise MemoryValidationError(
            f"{field_name} must be a timezone-aware datetime or ISO-8601 string"
        )

    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise MemoryValidationError(f"{field_name} must include a timezone")
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _timestamp_value(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _validate_owner_id(owner_id: Any) -> str:
    if not memory_types.check_owner_id(owner_id):
        raise MemoryValidationError("owner_id must be a non-empty string")
    # Do not strip here: owner_id is an authenticated identity, not free text.
    return owner_id


def _validate_memory_type(memory_type: Any) -> str:
    if not memory_types.check_memory_type(memory_type):
        allowed = ", ".join(sorted(memory_types.MEMORY_TYPES))
        raise MemoryValidationError(f"type must be one of: {allowed}")
    return memory_type


def _validate_content(content: Any) -> str:
    if not memory_types.check_memory_content(content):
        raise MemoryValidationError(
            "content must be a non-empty string of at most 500 characters"
        )
    return content


def _validate_source_message_id(source_message_id: Any) -> str:
    if not memory_types.check_source_message_id(source_message_id):
        raise MemoryValidationError("source_message_id must be a non-empty string")
    return source_message_id


def _validate_importance(value: Any, field_name: str = "importance") -> float:
    if not forgetting.check_importance(value):
        raise MemoryValidationError(f"{field_name} must be a finite number in [0, 1]")
    return float(value)


def _validate_reinforcement_count(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise MemoryValidationError(
            "reinforcement_count must be a non-negative integer"
        )
    return value


def _validate_confirmed_core(value: Any) -> bool:
    if type(value) is not bool:
        raise MemoryValidationError("confirmed_core must be a boolean")
    return value


def _validate_scope(value: Any) -> str:
    if value not in ALLOWED_SCOPES:
        raise MemoryValidationError(
            "scope must be one of: " + ", ".join(sorted(ALLOWED_SCOPES))
        )
    return value


def _validate_status(value: Any) -> str:
    if value not in ALLOWED_STATUSES:
        raise MemoryValidationError(
            "status must be one of: " + ", ".join(sorted(ALLOWED_STATUSES))
        )
    return value


def _validate_memory_id(value: Any) -> int:
    if type(value) is not int or value <= 0:
        raise MemoryValidationError("memory_id must be a positive integer")
    return value


def _validate_limit(value: Any, field_name: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise MemoryValidationError(f"{field_name} must be an integer >= {minimum}")
    return value


def _merge_changes(
    changes: Optional[Mapping[str, Any]],
    fields: Mapping[str, Any],
) -> dict[str, Any]:
    if changes is None:
        merged: dict[str, Any] = {}
    else:
        try:
            merged = dict(changes)
        except (TypeError, ValueError) as exc:
            raise TypeError("changes must be a mapping") from exc
    merged.update(fields)
    return merged


def _type_from_fields(data: Mapping[str, Any]) -> Any:
    has_type = "type" in data
    has_memory_type = "memory_type" in data
    if has_type and has_memory_type and data["type"] != data["memory_type"]:
        raise MemoryValidationError("type and memory_type disagree")
    if has_type:
        return data["type"]
    if has_memory_type:
        return data["memory_type"]
    return None


def _row_to_memory(row: sqlite3.Row) -> dict[str, Any]:
    memory = dict(row)
    memory["confirmed_core"] = bool(memory["confirmed_core"])
    memory["importance"] = float(memory["importance"])
    memory["strength_at_last_reinforcement"] = float(
        memory["strength_at_last_reinforcement"]
    )
    return memory


_MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: (
        """
        CREATE TABLE IF NOT EXISTS memories (
            memory_id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_id TEXT NOT NULL
                CHECK (length(owner_id) > 0 AND length(trim(owner_id)) > 0),
            type TEXT NOT NULL
                CHECK (type IN ('fact', 'preference', 'event', 'relationship')),
            content TEXT NOT NULL
                CHECK (length(trim(content)) > 0 AND length(content) <= 500),
            scope TEXT NOT NULL DEFAULT 'private'
                CHECK (scope IN ('private', 'shared')),
            status TEXT NOT NULL DEFAULT 'candidate'
                CHECK (status IN ('candidate', 'active', 'archived')),
            importance REAL NOT NULL
                CHECK (importance >= 0.0 AND importance <= 1.0),
            confirmed_core INTEGER NOT NULL DEFAULT 0
                CHECK (confirmed_core IN (0, 1)),
            reinforcement_count INTEGER NOT NULL DEFAULT 0
                CHECK (reinforcement_count >= 0),
            strength_at_last_reinforcement REAL NOT NULL
                CHECK (strength_at_last_reinforcement >= 0.0
                       AND strength_at_last_reinforcement <= 1.0),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            last_reinforced_at TEXT NOT NULL,
            source_message_id TEXT NOT NULL
                CHECK (length(trim(source_message_id)) > 0),
            content_version INTEGER NOT NULL DEFAULT 1
                CHECK (content_version >= 1),
            CONSTRAINT uq_memories_source_content
                UNIQUE (owner_id, source_message_id, type, content)
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_memories_owner_status_created
            ON memories (owner_id, status, created_at DESC, memory_id DESC)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_memories_owner_scope_status
            ON memories (owner_id, scope, status)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_memories_owner_reinforced
            ON memories (owner_id, last_reinforced_at)
        """,
    ),
    2: OUTBOX_MIGRATION_STATEMENTS,
    3: SYNC_CONTROL_MIGRATION_STATEMENTS,
}


class MemoryStore:
    """Thread-safe SQLite repository for owner-scoped memories.

    One connection per store is guarded by an ``RLock``.  SQLite serialises
    writes anyway, and this small boundary makes transactions and rollback
    explicit without leaking connections to callers.
    """

    def __init__(
        self,
        db_path: Any = None,
        *,
        timeout: float = 5.0,
        initialize: bool = True,
    ) -> None:
        try:
            timeout_value = float(timeout)
        except (TypeError, ValueError) as exc:
            raise ValueError("timeout must be a positive number") from exc
        if not math.isfinite(timeout_value) or timeout_value <= 0:
            raise ValueError("timeout must be a positive number")

        self.db_path = resolve_database_path(db_path)
        self.timeout = timeout_value
        self._lock = threading.RLock()
        # self.conn 存储当前对象的数据库连接
        # sqlite3.connect(db_path) 打开指定的 SQLite 数据库连接
        self._conn: Optional[sqlite3.Connection] = None
        self._schema_ready = False

        if initialize:
            try:
                self.initialize()
            except Exception:
                self.close()
                raise

    # ------------------------------------------------------------------
    # Connection and schema
    # ------------------------------------------------------------------
    def _open_connection_locked(self) -> None:
        if self._conn is not None:
            return

        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

        conn = sqlite3.connect(
            self.db_path,
            timeout=self.timeout,
            isolation_level=None,
            check_same_thread=False,
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout = {int(self.timeout * 1000)}")
            conn.execute("PRAGMA foreign_keys = ON")
            if self.db_path != ":memory:":
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = NORMAL")
        except BaseException:
            conn.close()
            raise
        self._conn = conn
        self._schema_ready = False

    def _validate_schema_locked(self) -> None:
        conn = self._conn
        if conn is None:
            raise MemoryStoreError("database connection is not open")

        required = _required_schema_tables()
        placeholders = ", ".join("?" for _ in required)
        rows = conn.execute(
            "SELECT name FROM sqlite_master "
            f"WHERE type = 'table' AND name IN ({placeholders})",
            required,
        ).fetchall()
        present = {row[0] for row in rows}
        missing = [name for name in required if name not in present]
        if missing:
            raise MemorySchemaError(
                "database schema is missing required table(s): "
                + ", ".join(missing)
            )

    def _initialize_schema_locked(self) -> None:
        conn = self._conn
        if conn is None:
            raise MemoryStoreError("database connection is not open")

        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version > SCHEMA_VERSION:
            raise MemorySchemaError(
                f"database schema v{version} is newer than supported v{SCHEMA_VERSION}"
            )
        if version == SCHEMA_VERSION:
            self._validate_schema_locked()
            self._schema_ready = True
            return

        try:
            conn.execute("BEGIN IMMEDIATE")
            current = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current > SCHEMA_VERSION:
                raise MemorySchemaError(
                    f"database schema v{current} is newer than supported "
                    f"v{SCHEMA_VERSION}"
                )
            for target in range(current + 1, SCHEMA_VERSION + 1):
                statements = _MIGRATIONS.get(target)
                if statements is None:
                    raise MemorySchemaError(
                        f"missing migration for schema v{target}"
                    )
                for statement in statements:
                    conn.execute(statement)
                conn.execute(f"PRAGMA user_version = {target}")
            self._validate_schema_locked()
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise

        self._schema_ready = True

    def _ensure_ready_locked(self) -> None:
        self._open_connection_locked()
        if not self._schema_ready:
            self._initialize_schema_locked()

    def initialize(self) -> "MemoryStore":
        """Create/upgrade the database schema and return ``self``."""

        with self._lock:
            try:
                self._open_connection_locked()
                self._initialize_schema_locked()
            except MemoryStoreError:
                raise
            except sqlite3.Error as exc:
                raise MemorySchemaError(
                    f"failed to initialize memory database: {exc}"
                ) from exc
        return self

    def close(self) -> None:
        """Close the current connection.  The next operation reopens it."""

        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
            self._schema_ready = False

    def __enter__(self) -> "MemoryStore":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    @contextmanager
    def _write_transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._conn
        if conn is None:
            raise MemoryStoreError("database connection is not open")
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise

    @contextmanager
    def _infrastructure_transaction(self) -> Iterator[sqlite3.Connection]:
        """Trusted low-level transaction used by the outbox worker.

        This is deliberately private: it bypasses per-owner memory CRUD and
        must never be exposed as an application API.  Network/model calls must
        happen after this context exits, never while the write lock is held.
        """

        with self._lock:
            self._ensure_ready_locked()
            with self._write_transaction() as conn:
                yield conn

    def _enqueue_event_locked(
        self,
        conn: sqlite3.Connection,
        memory: Mapping[str, Any],
        operation: str,
        created_at: Any = None,
    ) -> int:
        return enqueue_vector_event(
            conn,
            memory_id=int(memory["memory_id"]),
            owner_id=memory["owner_id"],
            operation=operation,
            content_version=int(memory["content_version"]),
            created_at=created_at if created_at is not None else memory["updated_at"],
        )

    def _enqueue_transition_locked(
        self,
        conn: sqlite3.Connection,
        before: Optional[Mapping[str, Any]],
        after: Mapping[str, Any],
    ) -> Optional[int]:
        operation = plan_memory_event(before, after)
        if operation is None:
            return None
        return self._enqueue_event_locked(
            conn,
            after,
            operation,
            created_at=after["updated_at"],
        )

    # ------------------------------------------------------------------
    # Input preparation
    # ------------------------------------------------------------------
    def _prepare_insert(self, data: Mapping[str, Any]) -> dict[str, Any]:
        unknown = set(data) - _INSERT_FIELDS
        if unknown:
            raise MemoryValidationError(
                "unknown memory field(s): " + ", ".join(sorted(unknown))
            )

        owner_id = _validate_owner_id(data.get("owner_id"))
        memory_type = _validate_memory_type(_type_from_fields(data))
        content = _validate_content(data.get("content"))
        source_message_id = _validate_source_message_id(
            data.get("source_message_id")
        )
        importance = _validate_importance(data.get("importance"))

        scope = _validate_scope(data.get("scope", "private"))
        status = _validate_status(data.get("status", "candidate"))
        confirmed_core = _validate_confirmed_core(
            data.get("confirmed_core", False)
        )
        reinforcement_count = _validate_reinforcement_count(
            data.get("reinforcement_count", 0)
        )

        now = _utc_now()
        created_raw = data.get("created_at")
        created_at = (
            _normalize_timestamp(created_raw, "created_at")
            if created_raw is not None
            else _normalize_timestamp(now, "created_at")
        )
        last_raw = data.get("last_reinforced_at")
        last_reinforced_at = (
            _normalize_timestamp(last_raw, "last_reinforced_at")
            if last_raw is not None
            else created_at
        )
        if _timestamp_value(last_reinforced_at) < _timestamp_value(created_at):
            raise MemoryValidationError(
                "last_reinforced_at must not be earlier than created_at"
            )

        strength_raw = data.get("strength_at_last_reinforcement")
        strength = (
            _validate_importance(
                strength_raw, "strength_at_last_reinforcement"
            )
            if strength_raw is not None
            else importance
        )
        if strength > importance:
            raise MemoryValidationError(
                "strength_at_last_reinforcement must not exceed importance"
            )

        return {
            "owner_id": owner_id,
            "type": memory_type,
            "content": content,
            "scope": scope,
            "status": status,
            "importance": importance,
            "confirmed_core": 1 if confirmed_core else 0,
            "reinforcement_count": reinforcement_count,
            "strength_at_last_reinforcement": strength,
            "created_at": created_at,
            "updated_at": _normalize_timestamp(now, "updated_at"),
            "last_reinforced_at": last_reinforced_at,
            "source_message_id": source_message_id,
            "content_version": 1,
        }

    def _prepare_update(
        self,
        row: sqlite3.Row,
        changes: Mapping[str, Any],
    ) -> dict[str, Any]:
        unknown = set(changes) - _UPDATE_FIELDS
        if unknown:
            immutable = unknown & _IMMUTABLE_FIELDS
            if immutable:
                raise MemoryValidationError(
                    "immutable memory field(s): " + ", ".join(sorted(immutable))
                )
            raise MemoryValidationError(
                "unknown memory field(s): " + ", ".join(sorted(unknown))
            )

        current = _row_to_memory(row)
        if "type" in changes or "memory_type" in changes:
            current["type"] = _validate_memory_type(_type_from_fields(changes))
        if "content" in changes:
            current["content"] = _validate_content(changes["content"])
        if "source_message_id" in changes:
            current["source_message_id"] = _validate_source_message_id(
                changes["source_message_id"]
            )
        if "scope" in changes:
            current["scope"] = _validate_scope(changes["scope"])
        if "status" in changes:
            current["status"] = _validate_status(changes["status"])
        if "importance" in changes:
            current["importance"] = _validate_importance(changes["importance"])
        if "confirmed_core" in changes:
            current["confirmed_core"] = _validate_confirmed_core(
                changes["confirmed_core"]
            )
        if "reinforcement_count" in changes:
            current["reinforcement_count"] = _validate_reinforcement_count(
                changes["reinforcement_count"]
            )
        if "last_reinforced_at" in changes:
            current["last_reinforced_at"] = _normalize_timestamp(
                changes["last_reinforced_at"], "last_reinforced_at"
            )
        if "strength_at_last_reinforcement" in changes:
            current["strength_at_last_reinforcement"] = _validate_importance(
                changes["strength_at_last_reinforcement"],
                "strength_at_last_reinforcement",
            )

        if (
            current["strength_at_last_reinforcement"]
            > current["importance"]
        ):
            raise MemoryValidationError(
                "strength_at_last_reinforcement must not exceed importance"
            )
        if (
            _timestamp_value(current["last_reinforced_at"])
            < _timestamp_value(current["created_at"])
        ):
            raise MemoryValidationError(
                "last_reinforced_at must not be earlier than created_at"
            )

        content_changed = current["content"] != row["content"]
        current["content_version"] = int(row["content_version"]) + (
            1 if content_changed else 0
        )
        current["updated_at"] = _normalize_timestamp(_utc_now(), "updated_at")
        return current

    # ------------------------------------------------------------------
    # Create
    # ------------------------------------------------------------------
    def add_memory(
        self,
        memory: Optional[Mapping[str, Any]] = None,
        **fields: Any,
    ) -> dict[str, Any]:
        """Insert a memory.

        ``memory`` can be the dict produced by
        ``core.memory.memory_types.create_memory`` after adding
        ``importance``.  Keyword fields are also accepted, e.g.::

            store.add_memory(
                owner_id="owner-1",
                type="preference",
                content="喜欢草莓蛋糕",
                source_message_id="chat_001",
                importance=0.7,
            )
        """

        data = _merge_changes(memory, fields)
        values = self._prepare_insert(data)
        columns = (
            "owner_id, type, content, scope, status, importance, "
            "confirmed_core, reinforcement_count, "
            "strength_at_last_reinforcement, created_at, updated_at, "
            "last_reinforced_at, source_message_id, content_version"
        )
        placeholders = ", ".join("?" for _ in range(14))
        sql = f"INSERT INTO memories ({columns}) VALUES ({placeholders})"

        try:
            with self._lock:
                self._ensure_ready_locked()
                with self._write_transaction() as conn:
                    cursor = conn.execute(
                        sql,
                        (
                            values["owner_id"],
                            values["type"],
                            values["content"],
                            values["scope"],
                            values["status"],
                            values["importance"],
                            values["confirmed_core"],
                            values["reinforcement_count"],
                            values["strength_at_last_reinforcement"],
                            values["created_at"],
                            values["updated_at"],
                            values["last_reinforced_at"],
                            values["source_message_id"],
                            values["content_version"],
                        ),
                    )
                    row = conn.execute(
                        "SELECT * FROM memories WHERE memory_id = ?",
                        (cursor.lastrowid,),
                    ).fetchone()
                    memory = _row_to_memory(row)
                    self._enqueue_transition_locked(conn, None, memory)
                    return memory
        except MemoryStoreError:
            raise
        except sqlite3.IntegrityError as exc:
            if "UNIQUE constraint failed" in str(exc):
                raise MemoryConflictError(
                    "the same owner/source/type/content memory already exists"
                ) from exc
            raise MemoryStoreError(f"failed to insert memory: {exc}") from exc
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"failed to insert memory: {exc}") from exc

    def create_memory(
        self,
        owner_id: Any,
        memory_type: Any,
        content: Any,
        source_message_id: Any,
        importance: Any,
        **options: Any,
    ) -> dict[str, Any]:
        """Convenience wrapper around the existing ``create_memory`` helper."""

        memory = memory_types.create_memory(
            owner_id,
            memory_type,
            content,
            source_message_id,
        )
        memory["importance"] = importance
        memory.update(options)
        return self.add_memory(memory)

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------
    def get_memory(self, memory_id: Any, owner_id: Any) -> dict[str, Any]:
        """Return one owner-scoped memory or raise ``MemoryNotFoundError``."""

        memory_id = _validate_memory_id(memory_id)
        owner_id = _validate_owner_id(owner_id)
        try:
            with self._lock:
                self._ensure_ready_locked()
                row = self._conn.execute(
                    "SELECT * FROM memories WHERE memory_id = ? AND owner_id = ?",
                    (memory_id, owner_id),
                ).fetchone()
        except MemoryStoreError:
            raise
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"failed to read memory: {exc}") from exc

        if row is None:
            raise MemoryNotFoundError("memory not found for this owner")
        return _row_to_memory(row)

    def list_memories(
        self,
        owner_id: Any,
        *,
        status: Optional[str] = None,
        scope: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """List owner-scoped memories, newest first.

        Archived rows are included unless ``status='archived'`` or another
        status is requested.  ``limit`` is capped at 500.
        """

        owner_id = _validate_owner_id(owner_id)
        if status is not None:
            status = _validate_status(status)
        if scope is not None:
            scope = _validate_scope(scope)
        limit = _validate_limit(limit, "limit", minimum=1)
        if limit > MAX_LIST_LIMIT:
            raise MemoryValidationError(
                f"limit must not exceed {MAX_LIST_LIMIT}"
            )
        offset = _validate_limit(offset, "offset", minimum=0)

        clauses = ["owner_id = ?"]
        parameters: list[Any] = [owner_id]
        if status is not None:
            clauses.append("status = ?")
            parameters.append(status)
        if scope is not None:
            clauses.append("scope = ?")
            parameters.append(scope)
        parameters.extend((limit, offset))
        sql = (
            "SELECT * FROM memories WHERE "
            + " AND ".join(clauses)
            + " ORDER BY created_at DESC, memory_id DESC LIMIT ? OFFSET ?"
        )

        try:
            with self._lock:
                self._ensure_ready_locked()
                rows = self._conn.execute(sql, tuple(parameters)).fetchall()
        except MemoryStoreError:
            raise
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"failed to list memories: {exc}") from exc
        return [_row_to_memory(row) for row in rows]

    # ------------------------------------------------------------------
    # Update / archive
    # ------------------------------------------------------------------
    def update_memory(
        self,
        memory_id: Any,
        owner_id: Any,
        changes: Optional[Mapping[str, Any]] = None,
        **fields: Any,
    ) -> dict[str, Any]:
        """Update mutable fields and return the fresh row.

        ``memory_id``, ``owner_id``, ``created_at``, ``updated_at`` and
        ``content_version`` are managed by the store and cannot be changed by
        callers.  Content changes increment ``content_version``.
        """

        memory_id = _validate_memory_id(memory_id)
        owner_id = _validate_owner_id(owner_id)
        merged = _merge_changes(changes, fields)
        if not merged:
            return self.get_memory(memory_id, owner_id)

        try:
            with self._lock:
                self._ensure_ready_locked()
                with self._write_transaction() as conn:
                    row = conn.execute(
                        "SELECT * FROM memories "
                        "WHERE memory_id = ? AND owner_id = ?",
                        (memory_id, owner_id),
                    ).fetchone()
                    if row is None:
                        raise MemoryNotFoundError(
                            "memory not found for this owner"
                        )
                    before = _row_to_memory(row)

                    values = self._prepare_update(row, merged)
                    cursor = conn.execute(
                        """
                        UPDATE memories SET
                            type = ?,
                            content = ?,
                            scope = ?,
                            status = ?,
                            importance = ?,
                            confirmed_core = ?,
                            reinforcement_count = ?,
                            strength_at_last_reinforcement = ?,
                            source_message_id = ?,
                            last_reinforced_at = ?,
                            content_version = ?,
                            updated_at = ?
                        WHERE memory_id = ? AND owner_id = ?
                        """,
                        (
                            values["type"],
                            values["content"],
                            values["scope"],
                            values["status"],
                            values["importance"],
                            1 if values["confirmed_core"] else 0,
                            values["reinforcement_count"],
                            values["strength_at_last_reinforcement"],
                            values["source_message_id"],
                            values["last_reinforced_at"],
                            values["content_version"],
                            values["updated_at"],
                            memory_id,
                            owner_id,
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise MemoryNotFoundError(
                            "memory not found for this owner"
                        )
                    updated = conn.execute(
                        "SELECT * FROM memories "
                        "WHERE memory_id = ? AND owner_id = ?",
                        (memory_id, owner_id),
                    ).fetchone()
                    if updated is None:
                        raise MemoryNotFoundError(
                            "memory not found for this owner"
                        )
                    after = _row_to_memory(updated)
                    self._enqueue_transition_locked(conn, before, after)
                    return after
        except MemoryStoreError:
            raise
        except sqlite3.IntegrityError as exc:
            if "UNIQUE constraint failed" in str(exc):
                raise MemoryConflictError(
                    "the same owner/source/type/content memory already exists"
                ) from exc
            raise MemoryStoreError(f"failed to update memory: {exc}") from exc
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"failed to update memory: {exc}") from exc

    def reinforce_memory(
        self,
        memory_id: Any,
        owner_id: Any,
        current_time: Any = None,
    ) -> dict[str, Any]:
        """Apply the existing forgetting/reinforcement algorithm atomically."""

        memory_id = _validate_memory_id(memory_id)
        owner_id = _validate_owner_id(owner_id)
        if current_time is None:
            reinforcement_dt = _utc_now()
        elif isinstance(current_time, datetime):
            reinforcement_dt = current_time
        elif isinstance(current_time, str):
            try:
                reinforcement_dt = datetime.fromisoformat(current_time)
            except ValueError as exc:
                raise MemoryValidationError(
                    "current_time must be an ISO-8601 timestamp"
                ) from exc
        else:
            raise MemoryValidationError(
                "current_time must be a timezone-aware datetime or ISO-8601 string"
            )
        reinforcement_text = _normalize_timestamp(
            reinforcement_dt, "current_time"
        )
        reinforcement_dt = datetime.fromisoformat(reinforcement_text)

        try:
            with self._lock:
                self._ensure_ready_locked()
                with self._write_transaction() as conn:
                    row = conn.execute(
                        "SELECT * FROM memories "
                        "WHERE memory_id = ? AND owner_id = ?",
                        (memory_id, owner_id),
                    ).fetchone()
                    if row is None:
                        raise MemoryNotFoundError(
                            "memory not found for this owner"
                        )
                    before = _row_to_memory(row)

                    algorithm_memory = {
                        "importance": float(row["importance"]),
                        "created_at": row["created_at"],
                        "last_reinforced_at": row["last_reinforced_at"],
                        "strength_at_last_reinforcement": float(
                            row["strength_at_last_reinforcement"]
                        ),
                        "reinforcement_count": int(row["reinforcement_count"]),
                        "confirmed_core": bool(row["confirmed_core"]),
                    }
                    try:
                        reinforced = forgetting.reinforce_memory(
                            algorithm_memory, reinforcement_dt
                        )
                    except ValueError as exc:
                        raise MemoryValidationError(
                            f"cannot reinforce memory: {exc}"
                        ) from exc

                    new_count = _validate_reinforcement_count(
                        reinforced["reinforcement_count"]
                    )
                    new_strength = _validate_importance(
                        reinforced["strength_at_last_reinforcement"],
                        "strength_at_last_reinforcement",
                    )
                    new_last = _normalize_timestamp(
                        reinforced["last_reinforced_at"], "last_reinforced_at"
                    )
                    if new_strength > float(row["importance"]):
                        raise MemoryStoreError(
                            "reinforcement produced strength above importance"
                        )

                    cursor = conn.execute(
                        """
                        UPDATE memories SET
                            reinforcement_count = ?,
                            strength_at_last_reinforcement = ?,
                            last_reinforced_at = ?,
                            updated_at = ?
                        WHERE memory_id = ? AND owner_id = ?
                        """,
                        (
                            new_count,
                            new_strength,
                            new_last,
                            _normalize_timestamp(_utc_now(), "updated_at"),
                            memory_id,
                            owner_id,
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise MemoryNotFoundError(
                            "memory not found for this owner"
                        )
                    updated = conn.execute(
                        "SELECT * FROM memories "
                        "WHERE memory_id = ? AND owner_id = ?",
                        (memory_id, owner_id),
                    ).fetchone()
                    after = _row_to_memory(updated)
                    self._enqueue_transition_locked(conn, before, after)
                    return after
        except MemoryStoreError:
            raise
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"failed to reinforce memory: {exc}") from exc

    def archive_memory(self, memory_id: Any, owner_id: Any) -> dict[str, Any]:
        """Mark a memory archived; it is never implicitly deleted."""

        memory_id = _validate_memory_id(memory_id)
        owner_id = _validate_owner_id(owner_id)
        try:
            with self._lock:
                self._ensure_ready_locked()
                with self._write_transaction() as conn:
                    row = conn.execute(
                        "SELECT * FROM memories "
                        "WHERE memory_id = ? AND owner_id = ?",
                        (memory_id, owner_id),
                    ).fetchone()
                    if row is None:
                        raise MemoryNotFoundError(
                            "memory not found for this owner"
                        )
                    before = _row_to_memory(row)
                    if row["status"] != "archived":
                        conn.execute(
                            "UPDATE memories SET status = 'archived', updated_at = ? "
                            "WHERE memory_id = ? AND owner_id = ?",
                            (
                                _normalize_timestamp(_utc_now(), "updated_at"),
                                memory_id,
                                owner_id,
                            ),
                        )
                        row = conn.execute(
                            "SELECT * FROM memories "
                            "WHERE memory_id = ? AND owner_id = ?",
                            (memory_id, owner_id),
                        ).fetchone()
                        after = _row_to_memory(row)
                        self._enqueue_transition_locked(conn, before, after)
                        return after
                    return before
        except MemoryStoreError:
            raise
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"failed to archive memory: {exc}") from exc

    # ------------------------------------------------------------------
    # Delete
    # ------------------------------------------------------------------
    def delete_memory(self, memory_id: Any, owner_id: Any) -> bool:
        """Hard-delete an owner's memory and report whether a row was removed."""

        memory_id = _validate_memory_id(memory_id)
        owner_id = _validate_owner_id(owner_id)
        try:
            with self._lock:
                self._ensure_ready_locked()
                with self._write_transaction() as conn:
                    row = conn.execute(
                        "SELECT * FROM memories "
                        "WHERE memory_id = ? AND owner_id = ?",
                        (memory_id, owner_id),
                    ).fetchone()
                    if row is None:
                        return False
                    memory = _row_to_memory(row)
                    cursor = conn.execute(
                        "DELETE FROM memories "
                        "WHERE memory_id = ? AND owner_id = ?",
                        (memory_id, owner_id),
                    )
                    if cursor.rowcount != 1:
                        return False
                    self._enqueue_event_locked(
                        conn,
                        memory,
                        OUTBOX_OPERATION_DELETE,
                        created_at=_normalize_timestamp(_utc_now(), "updated_at"),
                    )
                    return True
        except MemoryStoreError:
            raise
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"failed to delete memory: {exc}") from exc


__all__ = [
    "DEFAULT_DB_PATH",
    "MAX_LIST_LIMIT",
    "SCHEMA_VERSION",
    "MemoryConflictError",
    "MemoryNotFoundError",
    "MemorySchemaError",
    "MemoryStore",
    "MemoryStoreError",
    "MemoryValidationError",
    "resolve_database_path",
]

import os
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.memory.forgetting import get_memory_current_strength
from core.memory.importance import calculate_importance
from core.memory.memory_store import (
    SCHEMA_VERSION,
    MemoryConflictError,
    MemoryNotFoundError,
    MemorySchemaError,
    MemoryStore,
    MemoryStoreError,
    MemoryValidationError,
)
from core.memory.memory_types import create_memory


class MemoryStoreTests(unittest.TestCase):
    """The store is always tested against a temporary database."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.db_path = Path(self.temp_dir.name) / "memory.db"
        self.store = MemoryStore(self.db_path)
        self.addCleanup(self.store.close)
        self.owner_id = "owner-a"
        self.other_owner_id = "owner-b"
        self._source_counter = 0

    def next_source(self):
        self._source_counter += 1
        return f"chat_{self._source_counter:04d}"

    def add_memory(self, **overrides):
        fields = {
            "owner_id": self.owner_id,
            "type": "preference",
            "content": "主人喜欢草莓蛋糕",
            "source_message_id": self.next_source(),
            "importance": 0.7,
        }
        fields.update(overrides)
        return self.store.add_memory(**fields)

    # 1. 数据库初始化成功
    def test_01_initialization_creates_schema(self):
        self.assertTrue(self.db_path.exists())

        with sqlite3.connect(self.db_path) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            columns = {
                row[1]
                for row in conn.execute("PRAGMA table_info(memories)").fetchall()
            }
            indexes = {
                row[1]
                for row in conn.execute("PRAGMA index_list(memories)").fetchall()
            }

        self.assertEqual(version, SCHEMA_VERSION)
        self.assertEqual(
            columns,
            {
                "memory_id",
                "owner_id",
                "type",
                "content",
                "scope",
                "status",
                "importance",
                "confirmed_core",
                "reinforcement_count",
                "strength_at_last_reinforcement",
                "created_at",
                "updated_at",
                "last_reinforced_at",
                "source_message_id",
                "content_version",
            },
        )
        self.assertIn("idx_memories_owner_status_created", indexes)
        self.assertIn("idx_memories_owner_scope_status", indexes)
        self.assertIn("idx_memories_owner_reinforced", indexes)

    def test_01b_schema_version_is_rejected_when_too_new(self):
        new_db = Path(self.temp_dir.name) / "future.db"
        with sqlite3.connect(new_db) as conn:
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")

        with self.assertRaises(MemorySchemaError):
            MemoryStore(new_db)

    def test_01c_environment_path_is_used(self):
        env_path = Path(self.temp_dir.name) / "configured" / "memory.db"
        with patch.dict(
            os.environ,
            {"TIANBAO_MEMORY_DB": str(env_path)},
            clear=False,
        ):
            store = MemoryStore()
        self.addCleanup(store.close)

        self.assertEqual(store.db_path, str(env_path.resolve()))
        self.assertTrue(env_path.exists())

    # 2. 插入记忆成功，并且兼容现有 memory_types / importance
    def test_02_insert_memory_and_defaults(self):
        base = create_memory(
            self.owner_id,
            "preference",
            "主人喜欢草莓蛋糕",
            "chat_0001",
        )
        base["importance"] = calculate_importance("preference", True)

        memory = self.store.add_memory(base)

        self.assertIsInstance(memory["memory_id"], int)
        self.assertGreater(memory["memory_id"], 0)
        self.assertEqual(memory["owner_id"], self.owner_id)
        self.assertEqual(memory["type"], "preference")
        self.assertEqual(memory["content"], "主人喜欢草莓蛋糕")
        self.assertEqual(memory["scope"], "private")
        self.assertEqual(memory["status"], "candidate")
        self.assertIs(memory["confirmed_core"], False)
        self.assertEqual(memory["reinforcement_count"], 0)
        self.assertAlmostEqual(memory["importance"], 0.9)
        self.assertAlmostEqual(
            memory["strength_at_last_reinforcement"],
            memory["importance"],
        )
        self.assertEqual(memory["created_at"], memory["last_reinforced_at"])
        self.assertTrue(memory["created_at"].endswith("+00:00"))
        self.assertTrue(memory["updated_at"].endswith("+00:00"))
        self.assertEqual(memory["content_version"], 1)

    def test_02a_create_memory_wrapper_matches_existing_helper(self):
        memory = self.store.create_memory(
            self.owner_id,
            "relationship",
            "主人是阗宝最重要的人",
            self.next_source(),
            0.9,
            status="active",
            confirmed_core=True,
        )

        self.assertEqual(memory["type"], "relationship")
        self.assertEqual(memory["status"], "active")
        self.assertIs(memory["confirmed_core"], True)
        self.assertAlmostEqual(memory["importance"], 0.9)

    def test_02b_timestamps_are_normalized_to_utc(self):
        memory = self.store.add_memory(
            owner_id=self.owner_id,
            type="fact",
            content="主人的生日是十一月一日",
            source_message_id=self.next_source(),
            importance=0.6,
            created_at="2026-11-01T08:00:00+08:00",
        )

        self.assertEqual(
            memory["created_at"],
            "2026-11-01T00:00:00.000000+00:00",
        )
        self.assertEqual(memory["last_reinforced_at"], memory["created_at"])

    # 3. 查询已有记忆成功
    def test_03_get_and_list_memories(self):
        first = self.add_memory(content="第一条记忆", status="active")
        second = self.add_memory(
            content="第二条记忆",
            type="event",
            importance=0.4,
        )

        loaded = self.store.get_memory(first["memory_id"], self.owner_id)
        self.assertEqual(loaded, first)

        all_memories = self.store.list_memories(self.owner_id)
        self.assertEqual(
            {memory["memory_id"] for memory in all_memories},
            {first["memory_id"], second["memory_id"]},
        )

        active_memories = self.store.list_memories(
            self.owner_id, status="active"
        )
        self.assertEqual(
            [memory["memory_id"] for memory in active_memories],
            [first["memory_id"]],
        )

        candidates = self.store.list_memories(
            self.owner_id, status="candidate", scope="private"
        )
        self.assertEqual(
            [memory["memory_id"] for memory in candidates],
            [second["memory_id"]],
        )

    # 4. 查询不存在的记忆
    def test_04_missing_memory_raises(self):
        with self.assertRaises(MemoryNotFoundError):
            self.store.get_memory(999999, self.owner_id)

        with self.assertRaises(MemoryNotFoundError):
            self.store.update_memory(999999, self.owner_id, content="新内容")

        with self.assertRaises(MemoryNotFoundError):
            self.store.archive_memory(999999, self.owner_id)

        self.assertFalse(self.store.delete_memory(999999, self.owner_id))

    # 5. 不同 owner_id 之间不能读取私人记忆
    def test_05_owner_isolation_on_read(self):
        memory = self.add_memory()

        with self.assertRaises(MemoryNotFoundError):
            self.store.get_memory(memory["memory_id"], self.other_owner_id)
        self.assertEqual(self.store.list_memories(self.other_owner_id), [])

        # shared 在当前阶段仍然必须经过 owner_id 隔离，不能仅凭 scope 绕过。
        shared = self.add_memory(
            content="共享范围但仍属于私人的记忆",
            scope="shared",
        )
        with self.assertRaises(MemoryNotFoundError):
            self.store.get_memory(shared["memory_id"], self.other_owner_id)
        self.assertEqual(self.store.list_memories(self.other_owner_id), [])

    # 6. 不同 owner_id 之间不能修改、归档或删除私人记忆
    def test_06_owner_isolation_on_write(self):
        memory = self.add_memory(content="原始内容")

        with self.assertRaises(MemoryNotFoundError):
            self.store.update_memory(
                memory["memory_id"],
                self.other_owner_id,
                content="越权修改",
            )
        with self.assertRaises(MemoryNotFoundError):
            self.store.archive_memory(
                memory["memory_id"], self.other_owner_id
            )
        self.assertFalse(
            self.store.delete_memory(
                memory["memory_id"], self.other_owner_id
            )
        )

        unchanged = self.store.get_memory(
            memory["memory_id"], self.owner_id
        )
        self.assertEqual(unchanged["content"], "原始内容")
        self.assertEqual(unchanged["status"], "candidate")

    # 7. 更新记忆强化状态
    def test_07_update_and_reinforce(self):
        now = datetime.now(timezone.utc)
        old = now - timedelta(days=10)
        memory = self.add_memory(
            content="主人喜欢热牛奶",
            created_at=old,
            last_reinforced_at=old,
            importance=0.7,
        )
        strength_before_reinforcement = get_memory_current_strength(
            memory, now
        )

        activated = self.store.update_memory(
            memory["memory_id"],
            self.owner_id,
            status="active",
        )
        self.assertEqual(activated["status"], "active")

        reinforced = self.store.reinforce_memory(
            memory["memory_id"],
            self.owner_id,
            current_time=now,
        )

        self.assertEqual(reinforced["reinforcement_count"], 1)
        self.assertGreater(
            reinforced["strength_at_last_reinforcement"],
            strength_before_reinforcement,
        )
        self.assertLessEqual(
            reinforced["strength_at_last_reinforcement"],
            reinforced["importance"],
        )
        self.assertNotEqual(
            reinforced["last_reinforced_at"],
            memory["last_reinforced_at"],
        )
        self.assertEqual(reinforced["status"], "active")
        self.assertEqual(reinforced["content_version"], 1)

        reloaded = self.store.get_memory(
            memory["memory_id"], self.owner_id
        )
        self.assertEqual(
            reloaded["reinforcement_count"],
            reinforced["reinforcement_count"],
        )
        self.assertAlmostEqual(
            reloaded["strength_at_last_reinforcement"],
            reinforced["strength_at_last_reinforcement"],
        )

    def test_07a_manual_reinforcement_state_update(self):
        now = datetime.now(timezone.utc)
        old = now - timedelta(days=5)
        memory = self.add_memory(
            created_at=old,
            last_reinforced_at=old,
        )

        reconciled = self.store.update_memory(
            memory["memory_id"],
            self.owner_id,
            reinforcement_count=2,
            strength_at_last_reinforcement=0.5,
            last_reinforced_at=now,
        )

        self.assertEqual(reconciled["reinforcement_count"], 2)
        self.assertAlmostEqual(
            reconciled["strength_at_last_reinforcement"], 0.5
        )
        self.assertEqual(
            reconciled["last_reinforced_at"],
            now.astimezone(timezone.utc).isoformat(timespec="microseconds"),
        )
        self.assertEqual(
            self.store.get_memory(memory["memory_id"], self.owner_id)[
                "reinforcement_count"
            ],
            2,
        )

    def test_07b_content_update_increments_version(self):
        memory = self.add_memory(content="旧内容")

        updated = self.store.update_memory(
            memory["memory_id"],
            self.owner_id,
            content="修正后的内容",
        )

        self.assertEqual(updated["content"], "修正后的内容")
        self.assertEqual(
            updated["content_version"], memory["content_version"] + 1
        )
        self.assertNotEqual(updated["updated_at"], memory["updated_at"])

        # 不修改内容时版本保持不变，避免未来无意义地重建 embedding。
        unchanged = self.store.update_memory(
            memory["memory_id"],
            self.owner_id,
            status="active",
        )
        self.assertEqual(
            unchanged["content_version"], updated["content_version"]
        )

    # 8. 归档记忆
    def test_08_archive_keeps_row(self):
        memory = self.add_memory()

        archived = self.store.archive_memory(
            memory["memory_id"], self.owner_id
        )
        self.assertEqual(archived["status"], "archived")
        self.assertEqual(
            self.store.get_memory(memory["memory_id"], self.owner_id)["status"],
            "archived",
        )

        archived_list = self.store.list_memories(
            self.owner_id, status="archived"
        )
        self.assertEqual(
            [row["memory_id"] for row in archived_list],
            [memory["memory_id"]],
        )
        self.assertEqual(
            self.store.list_memories(self.owner_id, status="active"),
            [],
        )

        # 重复归档保持幂等，不重置时间。
        archived_again = self.store.archive_memory(
            memory["memory_id"], self.owner_id
        )
        self.assertEqual(
            archived_again["updated_at"],
            archived["updated_at"],
        )

    # 9. 删除记忆
    def test_09_delete_memory(self):
        memory = self.add_memory()

        self.assertTrue(
            self.store.delete_memory(memory["memory_id"], self.owner_id)
        )
        with self.assertRaises(MemoryNotFoundError):
            self.store.get_memory(memory["memory_id"], self.owner_id)
        self.assertEqual(self.store.list_memories(self.owner_id), [])

        # 重复删除是幂等的，并报告没有删除任何行。
        self.assertFalse(
            self.store.delete_memory(memory["memory_id"], self.owner_id)
        )

    # 10. 数据库关闭并重新连接后，数据仍然存在
    def test_10_reconnect_preserves_data(self):
        memory = self.add_memory(content="需要持久化的记忆")
        self.store.close()

        reopened = MemoryStore(self.db_path)
        self.addCleanup(reopened.close)

        loaded = reopened.get_memory(memory["memory_id"], self.owner_id)
        self.assertEqual(loaded, memory)

        next_memory = reopened.add_memory(
            owner_id=self.owner_id,
            type="fact",
            content="重连后新增的记忆",
            source_message_id=self.next_source(),
            importance=0.6,
        )
        self.assertGreater(
            next_memory["memory_id"], memory["memory_id"]
        )

    # 11. 非法输入能够得到合理处理
    def test_11_invalid_input_is_rejected(self):
        valid = {
            "owner_id": self.owner_id,
            "type": "preference",
            "content": "合法内容",
            "source_message_id": self.next_source(),
            "importance": 0.7,
        }
        invalid_cases = [
            {"owner_id": ""},
            {"owner_id": "   "},
            {"owner_id": None},
            {"type": "unknown"},
            {"content": ""},
            {"content": "   "},
            {"content": "x" * 501},
            {"source_message_id": ""},
            {"importance": -0.1},
            {"importance": 1.1},
            {"importance": float("nan")},
            {"scope": "public"},
            {"status": "deleted"},
            {"confirmed_core": 1},
            {"reinforcement_count": -1},
            {"reinforcement_count": 1.5},
            {"created_at": "2026-01-01T00:00:00"},
            {"created_at": "not-a-time"},
            {
                "created_at": "2026-02-01T00:00:00+00:00",
                "last_reinforced_at": "2026-01-01T00:00:00+00:00",
            },
            {"strength_at_last_reinforcement": 0.9},
            {"unknown_field": True},
            {"memory_id": 123},
        ]

        for override in invalid_cases:
            with self.subTest(override=override):
                fields = dict(valid)
                fields.update(override)
                with self.assertRaises(MemoryValidationError):
                    self.store.add_memory(**fields)

        self.assertEqual(self.store.list_memories(self.owner_id), [])

        memory = self.add_memory()
        with self.assertRaises(MemoryValidationError):
            self.store.update_memory(
                memory["memory_id"],
                self.owner_id,
                {"owner_id": "owner-c"},
            )
        with self.assertRaises(MemoryValidationError):
            self.store.update_memory(
                memory["memory_id"], self.owner_id, created_at="2020-01-01T00:00:00+00:00"
            )
        with self.assertRaises(MemoryValidationError):
            self.store.update_memory(
                memory["memory_id"],
                self.owner_id,
                importance=0.1,
            )
        with self.assertRaises(MemoryValidationError):
            self.store.reinforce_memory(
                memory["memory_id"],
                self.owner_id,
                current_time="2026-01-01T00:00:00",
            )

        with self.assertRaises(MemoryValidationError):
            self.store.list_memories(self.owner_id, status="deleted")
        with self.assertRaises(MemoryValidationError):
            self.store.list_memories(self.owner_id, limit=0)
        with self.assertRaises(MemoryValidationError):
            self.store.list_memories(self.owner_id, limit=501)
        with self.assertRaises(MemoryValidationError):
            self.store.list_memories(self.owner_id, offset=-1)

    # 12. 更新失败时事务能够正确回滚
    def test_12_failed_update_rolls_back(self):
        memory = self.add_memory(content="回滚前的内容")
        before = self.store.get_memory(memory["memory_id"], self.owner_id)

        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TRIGGER force_update_failure
                BEFORE UPDATE ON memories
                BEGIN
                    SELECT RAISE(ABORT, 'forced update failure');
                END
                """
            )

        with self.assertRaises(MemoryStoreError):
            self.store.update_memory(
                memory["memory_id"],
                self.owner_id,
                content="不应写入的内容",
                status="active",
            )

        after = self.store.get_memory(memory["memory_id"], self.owner_id)
        self.assertEqual(after["content"], before["content"])
        self.assertEqual(after["status"], before["status"])
        self.assertEqual(after["updated_at"], before["updated_at"])

        # 回滚后连接仍然可用。
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("DROP TRIGGER force_update_failure")
        updated = self.store.update_memory(
            memory["memory_id"], self.owner_id, content="恢复后可更新"
        )
        self.assertEqual(updated["content"], "恢复后可更新")

    # 补充：唯一性约束、线程安全、SQL 注入防护
    def test_13_duplicate_memory_is_rejected(self):
        first = self.add_memory(
            source_message_id="chat_duplicate",
            content="重复的内容",
        )

        with self.assertRaises(MemoryConflictError):
            self.add_memory(
                source_message_id="chat_duplicate",
                content="重复的内容",
            )

        # 不同来源消息允许保存同一句话。
        second = self.add_memory(
            source_message_id="chat_other_source",
            content="重复的内容",
        )
        self.assertNotEqual(first["memory_id"], second["memory_id"])

    def test_14_threaded_writes_are_serialized(self):
        def insert(index):
            return self.store.add_memory(
                owner_id=self.owner_id,
                type="fact",
                content=f"并发记忆 {index}",
                source_message_id=f"thread_{index:03d}",
                importance=0.6,
            )

        with ThreadPoolExecutor(max_workers=4) as executor:
            memories = list(executor.map(insert, range(20)))

        self.assertEqual(len(memories), 20)
        self.assertEqual(
            len({memory["memory_id"] for memory in memories}), 20
        )
        listed = self.store.list_memories(self.owner_id, limit=500)
        self.assertEqual(len(listed), 20)

    def test_15_sql_injection_payload_is_stored_as_data(self):
        payload = "'); DROP TABLE memories; --"
        memory = self.add_memory(content=payload)

        self.assertEqual(
            self.store.get_memory(memory["memory_id"], self.owner_id)[
                "content"
            ],
            payload,
        )
        with sqlite3.connect(self.db_path) as conn:
            table = conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'table' AND name = 'memories'"
            ).fetchone()
        self.assertIsNotNone(table)


if __name__ == "__main__":
    unittest.main(verbosity=2)

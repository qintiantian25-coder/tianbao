
import unittest
from datetime import datetime, timezone, timedelta

from core.memory.forgetting import (
    calculate_memory_strength,
    calculate_reinforced_half_life,
    decide_memory_tier,
    get_half_life_by_tier,
    get_memory_current_strength,
    increase_reinforcement_count,
    update_memory_strength,
    update_memory_reinforcement_time,
    initialize_memory_state,
    reinforce_memory,
)


class TestMemoryForgetting(unittest.TestCase):
    """阗宝长期记忆遗忘与强化算法测试"""

    def setUp(self):
        """每次测试前准备一条新记忆"""
        self.memory = {
            "importance": 0.7,
            "created_at": "2026-11-01T00:00:00+00:00"
        }

        self.start_time = datetime(
            2026, 11, 1, tzinfo=timezone.utc
        )

        self.reinforcement_time = datetime(
            2026, 11, 16, tzinfo=timezone.utc
        )

    # 1. 测试记忆初始化
    def test_initialize_memory_state(self):
        original_memory = self.memory.copy()

        result = initialize_memory_state(self.memory)

        self.assertEqual(result["reinforcement_count"], 0)
        self.assertEqual(result["confirmed_core"], False)
        self.assertEqual(
            result["strength_at_last_reinforcement"], 0.7
        )
        self.assertEqual(
            result["last_reinforced_at"],
            self.memory["created_at"]
        )

        # 原始字典不能被修改
        self.assertEqual(self.memory, original_memory)

    # 2. 测试五级记忆分类
    def test_memory_tiers(self):
        self.assertEqual(
            decide_memory_tier(0.3), "temporary"
        )
        self.assertEqual(
            decide_memory_tier(0.5), "ordinary"
        )
        self.assertEqual(
            decide_memory_tier(0.7), "long_term_candidate"
        )
        self.assertEqual(
            decide_memory_tier(0.85), "long_term"
        )
        self.assertEqual(
            decide_memory_tier(0.95, True), "core"
        )

    # 3. 测试基础半衰期
    def test_half_life_by_tier(self):
        self.assertEqual(
            get_half_life_by_tier("temporary"), 2.0
        )
        self.assertEqual(
            get_half_life_by_tier("ordinary"), 10.0
        )
        self.assertEqual(
            get_half_life_by_tier("long_term_candidate"), 60.0
        )
        self.assertIsNone(
            get_half_life_by_tier("long_term")
        )
        self.assertIsNone(
            get_half_life_by_tier("core")
        )

    # 4. 测试指数遗忘曲线
    def test_memory_decay(self):
        result = calculate_memory_strength(
            importance=0.7,
            elapsed_days=60,
            half_life_days=60
        )

        # 经过一个半衰期，应当衰减到一半
        self.assertAlmostEqual(result, 0.35)

    # 5. 测试15天后的记忆强度
    def test_memory_strength_after_15_days(self):
        memory = initialize_memory_state(self.memory)

        result = get_memory_current_strength(
            memory,
            self.reinforcement_time
        )

        self.assertAlmostEqual(
            result,
            0.5886274906776001
        )

    # 6. 测试强化后半衰期延长
    def test_reinforced_half_life(self):
        result = calculate_reinforced_half_life(
            60, 2
        )

        self.assertEqual(result, 120)

        # 最大不能超过180天
        result = calculate_reinforced_half_life(
            60, 100
        )

        self.assertEqual(result, 180)

    # 7. 测试强化次数增加
    def test_increase_reinforcement_count(self):
        memory = initialize_memory_state(self.memory)

        new_memory = increase_reinforcement_count(memory)

        self.assertEqual(
            new_memory["reinforcement_count"], 1
        )
        self.assertEqual(
            memory["reinforcement_count"], 0
        )

    # 8. 测试强化后的强度恢复
    def test_update_memory_strength(self):
        memory = initialize_memory_state(self.memory)

        new_memory = update_memory_strength(
            memory, 0.35
        )

        self.assertAlmostEqual(
            new_memory["strength_at_last_reinforcement"],
            0.455
        )

        self.assertEqual(
            memory["strength_at_last_reinforcement"],
            0.7
        )

    # 9. 测试强化时间更新
    def test_update_reinforcement_time(self):
        memory = initialize_memory_state(self.memory)

        new_memory = update_memory_reinforcement_time(
            memory,
            self.reinforcement_time
        )

        self.assertEqual(
            new_memory["last_reinforced_at"],
            "2026-11-16T00:00:00+00:00"
        )

        self.assertEqual(
            memory["last_reinforced_at"],
            "2026-11-01T00:00:00+00:00"
        )

    # 10. 测试完整记忆生命周期
    def test_complete_memory_lifecycle(self):
        memory = initialize_memory_state(self.memory)
        original_memory = memory.copy()

        strength_before = get_memory_current_strength(
            memory,
            self.reinforcement_time
        )

        new_memory = reinforce_memory(
            memory,
            self.reinforcement_time
        )

        self.assertAlmostEqual(
            strength_before,
            0.5886274906776001
        )

        self.assertAlmostEqual(
            new_memory["strength_at_last_reinforcement"],
            0.62203924347432
        )

        self.assertEqual(
            new_memory["reinforcement_count"], 1
        )

        self.assertEqual(
            new_memory["last_reinforced_at"],
            "2026-11-16T00:00:00+00:00"
        )

        # 强化不能修改原始字典
        self.assertEqual(memory, original_memory)

    # 11. 测试强化后的继续遗忘
    def test_decay_after_reinforcement(self):
        memory = initialize_memory_state(self.memory)

        reinforced = reinforce_memory(
            memory,
            self.reinforcement_time
        )

        later_time = self.reinforcement_time + timedelta(
            days=10
        )

        later_strength = get_memory_current_strength(
            reinforced,
            later_time
        )

        self.assertLess(
            later_strength,
            reinforced["strength_at_last_reinforcement"]
        )

        self.assertGreater(later_strength, 0)

    # 12. 测试非法时间
    def test_invalid_time(self):
        memory = initialize_memory_state(self.memory)

        # 不带时区的 datetime 应被拒绝
        invalid_time = datetime(2026, 11, 16)

        with self.assertRaises(ValueError):
            reinforce_memory(memory, invalid_time)

    # 13. 测试强化时间不能倒退
    def test_reinforcement_time_cannot_go_backwards(self):
        memory = initialize_memory_state(self.memory)

        earlier_time = datetime(
            2026, 10, 1, tzinfo=timezone.utc
        )

        with self.assertRaises(ValueError):
            reinforce_memory(memory, earlier_time)

    # 14. 测试非法重要性
    def test_invalid_importance(self):
        with self.assertRaises(ValueError):
            decide_memory_tier(1.5)

        with self.assertRaises(ValueError):
            decide_memory_tier(-0.1)

    # 15. 测试长期记忆不随时间自动衰减
    def test_long_term_memory_no_decay(self):
        memory = {
            "importance": 0.85,
            "created_at": "2026-11-01T00:00:00+00:00"
        }

        memory = initialize_memory_state(memory)

        future_time = datetime(
            2027, 11, 1, tzinfo=timezone.utc
        )

        strength = get_memory_current_strength(
            memory, future_time
        )

        self.assertEqual(strength, 0.85)


if __name__ == "__main__":
    unittest.main()

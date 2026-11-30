import math
from datetime import datetime, timezone

# 计算当前记忆强度
def calculate_memory_strength(importance, elapsed_days, half_life_days):
    if check_half_life_days(half_life_days):
        if check_elapsed_days(elapsed_days):
            if check_importance(importance):
                memory_strength = importance * (2 ** (-elapsed_days / half_life_days))
            else:
                raise ValueError("Invalid importance")
        else:
            raise ValueError("Invalid elapsed_days")
    else:
        raise ValueError("Invalid half_life_days")
    return memory_strength

# 检查半衰期
def check_half_life_days(half_life_days):
    if type(half_life_days) == int or type(half_life_days) == float:
        if half_life_days > 0:
            if math.isfinite(half_life_days):
                return True
    return False

# 检查经过的天数
def check_elapsed_days(elapsed_days):
    if type(elapsed_days) == int or type(elapsed_days) == float:
        if elapsed_days >= 0:
            if math.isfinite(elapsed_days):
                return True
    return False

# 检查重要性
def check_importance(importance):
    if type(importance) == int or type(importance) == float:
        if 0 <= importance <= 1:
            if math.isfinite(importance):
                return True
    return False

# 决定记忆等级
def decide_memory_tier(importance, confirmed_core=False):
    # 1. 检查重要性是否合法
    if not check_importance(importance):
        raise ValueError("Invalid importance")

    # 2. 检查核心记忆确认标记是否合法
    if type(confirmed_core) != bool:
        raise ValueError("Invalid confirmed_core")

    # 3. 优先判断核心记忆
    if importance >= 0.9 and confirmed_core:
        return "core"

    # 4. 判断普通记忆等级
    if importance < 0.4:
        return "temporary"
    elif importance < 0.6:
        return "ordinary"
    elif importance < 0.8:
        return "long_term_candidate"
    else:
        return "long_term"

# 决定是否遗忘及衰减速度
def get_half_life_by_tier(memory_tier):
    if memory_tier == "temporary":
        return 2.0
    elif memory_tier == "ordinary":
        return 10.0
    elif memory_tier == "long_term_candidate":
        return 60.0
    elif memory_tier == "long_term" or memory_tier == "core":
        return None  # 长期记忆和核心记忆没有固定的半衰期
    else:
        raise ValueError("Invalid memory_tier")

# 计算当前记忆强度
def calculate_current_memory_strength(
        importance, 
        elapsed_days, 
        confirmed_core=False,
        reinforcement_count = 0
    ):
    if not check_importance(importance):
        raise ValueError("Invalid importance")
    if not check_elapsed_days(elapsed_days):
        raise ValueError("Invalid elapsed_days")
    if type(confirmed_core) != bool:
        raise ValueError("Invalid confirmed_core")
    if type(reinforcement_count) != int:
        raise ValueError("Invalid reinforcement_count")
    if reinforcement_count < 0:
        raise ValueError("Invalid reinforcement_count")
    memory_tier = decide_memory_tier(importance, confirmed_core)
    half_life_days = get_half_life_by_tier(memory_tier)
    if half_life_days is None:
        return importance  # 长期记忆和核心记忆不衰减
    else:
        half_life_days = calculate_reinforced_half_life(half_life_days, reinforcement_count)
        return calculate_memory_strength(importance, elapsed_days, half_life_days)

# 计算强化后的半衰期
def calculate_reinforced_half_life(half_life_days, reinforcement_count):
    if not check_half_life_days(half_life_days):
        raise ValueError("Invalid half_life_days")
    if type(reinforcement_count) != int:
        raise ValueError("Invalid reinforcement_count")
    if reinforcement_count < 0:
        raise ValueError("Invalid reinforcement_count")
    new_half_life_days = min(180, half_life_days * (1 + 0.5 * reinforcement_count))
    return new_half_life_days

# 记录最近一次强化时间
def calculate_elapsed_days(start_time, end_time):
    if check_memory_time(start_time) and check_memory_time(end_time):
        if end_time >= start_time:
            difference = end_time - start_time
            return difference.total_seconds() / 86400
        else:
            raise ValueError("end_time must be greater than or equal to start_time")
    else:
        raise ValueError("Invalid start_time or end_time")

def check_memory_time(time_value):
    if isinstance(time_value, datetime):
        if time_value.utcoffset() is not None:
            return True
    return False
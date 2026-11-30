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

# 记录最近一次强化时间距离初始时间的时间差
def calculate_elapsed_days(start_time, end_time):
    if check_memory_time(start_time) and check_memory_time(end_time):
        if end_time >= start_time:
            difference = end_time - start_time
            return difference.total_seconds() / 86400
        else:
            raise ValueError("end_time must be greater than or equal to start_time")
    else:
        raise ValueError("Invalid start_time or end_time")

# 检查记忆时间是否合法
def check_memory_time(time_value):
    if isinstance(time_value, datetime):
        if time_value.utcoffset() is not None:
            return True
    return False

# 计算强化后的记忆强度
def reinforce_memory_strength(current_strength, importance):
    if not check_importance(current_strength):
        raise ValueError("Invalid current_strength")
    if not check_importance(importance):
        raise ValueError("Invalid importance")
    if current_strength > importance:
        raise ValueError("current_strength cannot exceed importance")
    else:
        new_strength = min(1.0, current_strength + 0.3 * (importance - current_strength))
    return new_strength

# 强化后的记忆继续遗忘
def calculate_strength_since_reinforcement(
    strength_at_last_reinforcement,
    last_reinforced_at,
    current_time,
    half_life_days
):
    if not check_importance(strength_at_last_reinforcement):
        raise ValueError("Invalid strength_at_last_reinforcement")
    if not check_memory_time(last_reinforced_at):
        raise ValueError("Invalid last_reinforced_at")
    if not check_memory_time(current_time):
        raise ValueError("Invalid current_time")
    if current_time < last_reinforced_at:
        raise ValueError("current_time must be greater than or equal to last_reinforced_at")
    if not check_half_life_days(half_life_days):
        raise ValueError("Invalid half_life_days")

    elapsed_days = calculate_elapsed_days(last_reinforced_at, current_time)
    return calculate_memory_strength(strength_at_last_reinforcement, elapsed_days, half_life_days)

# 读取强化时间
def get_last_reinforced_time(memory):
    time_text = memory.get("last_reinforced_at")
    result = datetime.fromisoformat(time_text)
    return result

# 读取半衰期
def get_memory_half_life(memory):
    memory_tier = decide_memory_tier(memory["importance"], confirmed_core=memory.get("confirmed_core", False))
    half_life_days = get_half_life_by_tier(memory_tier)
    reinforcement_count = memory.get("reinforcement_count", 0)
    if half_life_days is not None:
        half_life_days = calculate_reinforced_half_life(half_life_days, reinforcement_count)
    return half_life_days

# 读取记忆当前强度
def get_memory_current_strength(memory, current_time):
    importance = memory["importance"]
    half_life_days = get_memory_half_life(memory)
    if half_life_days is None:
        return importance  # 长期记忆和核心记忆不衰减
    else:
        last_reinforced_at = get_last_reinforced_time(memory)
        return calculate_strength_since_reinforcement(
            memory["strength_at_last_reinforcement"],
            last_reinforced_at,
            current_time,
            half_life_days
        )

# 增加强化计数
def increase_reinforcement_count(memory):
    new_memory = memory.copy()
    new_memory["reinforcement_count"] = new_memory.get("reinforcement_count", 0)
    if not type(new_memory["reinforcement_count"]) == int:
        raise ValueError("Invalid reinforcement_count in memory")
    if new_memory["reinforcement_count"] < 0:
        raise ValueError("reinforcement_count cannot be negative")
    new_memory["reinforcement_count"] += 1
    return new_memory

# 更新强化后的记忆强度
def update_memory_strength(memory, current_strength):
    new_memory = memory.copy()
    if not check_importance(current_strength):
        raise ValueError("Invalid current_strength")
    new_memory["strength_at_last_reinforcement"] = reinforce_memory_strength(current_strength, new_memory["importance"])
    return new_memory

# 更新最近强化时间
def update_memory_reinforcement_time(memory, reinforcement_time):
    new_memory = memory.copy()
    if not check_memory_time(reinforcement_time):
        raise ValueError("Invalid reinforcement_time")
    # 把 Python 中的 datetime 时间对象转换为符合 ISO 8601 格式的字符串
    new_memory["last_reinforced_at"] = reinforcement_time.isoformat()
    return new_memory

def reinforce_memory(memory, current_time):
    if not check_memory_time(current_time):
        raise ValueError("Invalid current_time")
    if memory["last_reinforced_at"] is not None:
        last_reinforced_at = get_last_reinforced_time(memory)
        if current_time < last_reinforced_at:
            raise ValueError("current_time must be greater than or equal to last_reinforced_at")
    current_strength =  get_memory_current_strength(memory, current_time)
    new_memory = update_memory_strength(memory, current_strength)
    new_memory = increase_reinforcement_count(new_memory)
    new_memory = update_memory_reinforcement_time(new_memory, current_time)
    return new_memory

def initialize_memory_state(memory):
    new_memory = memory.copy()
    new_memory["reinforcement_count"] = 0
    new_memory["confirmed_core"] = False
    new_memory["strength_at_last_reinforcement"] = new_memory["importance"]
    new_memory["last_reinforced_at"] = new_memory["created_at"]
    return new_memory

if __name__ == "__main__":
    memory = {
        "importance": 0.7,
        "created_at": "2026-11-01T00:00:00+00:00"
    }

    memory = initialize_memory_state(memory)

    current_time = datetime(
        2026, 11, 16, tzinfo=timezone.utc
    )

    print("初始化后的记忆：", memory)

    print(
        "15天后的记忆强度：",
        get_memory_current_strength(memory, current_time)
    )

    new_memory = reinforce_memory(memory, current_time)

    print("强化后的记忆：", new_memory)
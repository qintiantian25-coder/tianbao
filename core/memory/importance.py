def calculate_base_importance(memory_type):
    if memory_type == "fact":
        return 0.6
    elif memory_type == "preference":
        return 0.7
    elif memory_type == "event":
        return 0.3
    elif memory_type == "relationship":
        return 0.8
    else:
        raise ValueError("Invalid memory type")

def calculate_repetition_bonus(mention_count):
    if type(mention_count) == int and mention_count >= 1:
        if mention_count == 1:
            return 0.0
        elif mention_count == 2:
            return 0.05
        elif mention_count == 3:
            return 0.1
        elif mention_count >= 4:
            return 0.15
    else:
        raise ValueError("Invalid mention count")

def calculate_importance(memory_type, explicit_remember, mention_count = 1):
    base_importance = calculate_base_importance(memory_type)
    repetition_bonus = calculate_repetition_bonus(mention_count)
    if check_explicit_remember(explicit_remember):
        if explicit_remember:
            final_importance = min(1.0, base_importance + 0.2 + repetition_bonus)
        else:
            final_importance = min(1.0, base_importance + repetition_bonus)
    else:
        raise ValueError("Invalid explicit_remember value")
    return round(final_importance, 2) # 函数返回保留两位小数

def check_explicit_remember(explicit_remember):
    if isinstance(explicit_remember, bool):
        return True
    else:
        return False


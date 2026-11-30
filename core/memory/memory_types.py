from datetime import datetime, timezone

# tianbao支持的四种记忆类型
MEMORY_TYPES = {
    "fact",
    "preference",
    "event",
    "relationship"
}

# 检查主人身份是否有效 
# isinstance()用于判断一个变量是否属于某种类型
# strip()用于去掉字符串的首尾空格
def check_owner_id(owner_id):
    if isinstance(owner_id, str):
        if owner_id.strip():
            return True
    return False

# 检查记忆类型
def check_memory_type(memory_type):
    if memory_type in MEMORY_TYPES:
        return True
    return False

# 检查记忆内容
def  check_memory_content(content):
    if isinstance(content, str):
        if content.strip():
            if len(content) <= 500:
                return True
    return False

def check_source_message_id(source_message_id):
    if isinstance(source_message_id, str):
        if source_message_id.strip():
            return True
    return False

def create_memory(owner_id, memory_type, content,source_message_id):
    if not check_owner_id(owner_id):
        raise ValueError("Invalid owner_id")
    if not check_memory_type(memory_type):
        raise ValueError("Invalid memory_type")
    if not check_memory_content(content):
        raise ValueError("Invalid content")
    if not check_source_message_id(source_message_id):
        raise ValueError("Invalid source_message_id")

    # 取得当前时间，要求返回UTC时间，保存这个时间对象
    now = datetime.now(timezone.utc)
    # 将时间转换为ISO 8601格式的字符串，便于存储和传输
    time_text = now.isoformat()

    memory = {
        "owner_id": owner_id, # 记忆属于谁
        "type": memory_type, # 记忆属于哪张类型
        "content": content, # 记忆的内容
        "source_message_id": source_message_id, # 信息来自哪条消息
        "status": "candidate", # 当前是候选记忆
        "scope": "private", # 默认属于私人记忆
        "created_at": time_text, # 记忆创建时间
    }

    return memory

if __name__ == "__main__":
    memory = create_memory(
        "zaizai",
        "preference",
        "仔仔喜欢草莓蛋糕",
        "chat_001"
    )
    print(memory)
    
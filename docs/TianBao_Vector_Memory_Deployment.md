# 阗宝长期记忆向量检索部署与使用说明

本文对应 TODO 48.8B。目标是让 SQLite 中的长期记忆通过本地
Qwen3-Embedding 生成向量、同步到 Qdrant，并能按中文问题执行安全的语义检索。

## 1. 当前服务器实际状态

已验证环境：

- 项目：`/home/student_server/Qtt/tianbao`
- Python：`Python 3.11.15`
- Python 环境：`/home/student_server/.venvs/tianbao-memory`
  - 使用 `model_loratrain_env` 作为 `--system-site-packages` 基础
  - `torch 2.7.1+cu126`
  - `transformers 4.51.3`
  - `numpy 2.4.6`
  - `qdrant-client 1.20.0`
- 模型：`/home/student_server/models/Qwen3-Embedding-0.6B`
  - 官方仓库：`Qwen/Qwen3-Embedding-0.6B`
  - 验证时 Hub revision：`97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3`
  - 维度：1024
- Qdrant：
  - 服务器**没有安装 Docker**，因此当前使用 **Qdrant Local 模式**
  - 未监听 6333/6334
  - 真实 HTTP Qdrant 尚未启动/验证
  - `deploy/memory/docker-compose.yml` 已准备，供未来有 Docker 的主机使用
- 现有 8025 MiniCPM 与 8030 TTS 未被修改或重启
- 本次真实模型验证使用 CPU；GPU 未占用
- 真实中文语义检索已完成（见第 10 节）

## 2. 架构与职责

```text
写记忆
  ↓
SQLite memories（权威数据）
  ↓ 同一事务
memory_vector_outbox（持久化事件）
  ↓
VectorOutboxWorker（per-memory 锁/租约/重试）
  ├─ Qwen3EmbeddingService（本地向量）
  └─ QdrantVectorIndexAdapter（索引）
          ↓
     Qdrant（可重建索引）

查询
  ↓
Qwen3EmbeddingService（query 向量）
  ↓
Qdrant owner/status/scope 过滤召回
  ↓
SQLite 按 memory_id + owner_id 二次查询
  ↓
校验 owner/status/scope/权限
  ↓
只返回 SQLite 当前内容
```

职责边界：

- SQLite：唯一权威记忆数据，包含内容、owner、状态、版本。
- Outbox：SQLite 与 Qdrant 之间的可靠同步队列。
- Qwen3-Embedding：本地生成 1024 维归一化向量。
- Qdrant：只保存向量和可过滤元数据，**不保存记忆正文**。
- Retriever：Qdrant 只是候选来源，最终授权和内容必须回查 SQLite。

## 3. 依赖与独立环境

不要把向量依赖强行安装进 Flask 运行时。当前使用独立 venv。

已创建的当前环境：

```bash
/home/student_server/miniconda/envs/model_loratrain_env/bin/python \
  -m venv --system-site-packages /home/student_server/.venvs/tianbao-memory

/home/student_server/.venvs/tianbao-memory/bin/pip install \
  -r deploy/memory/requirements-vector.txt
```

在新机器上若没有可复用的 torch 环境，可先创建独立 conda 环境，再安装
CPU 或 CUDA 版 PyTorch，然后安装 requirements：

```bash
conda create -n tianbao-vector python=3.11 -y
conda activate tianbao-vector

# CPU 示例
pip install torch --index-url https://download.pytorch.org/whl/cpu

pip install -r deploy/memory/requirements-vector.txt
```

GPU 环境请根据主机 CUDA 选择官方 PyTorch wheel。不要升级现有 vLLM 环境。

## 4. 模型下载与目录

模型不在 Git 仓库内。当前目录：

```text
/home/student_server/models/Qwen3-Embedding-0.6B
```

下载命令：

```bash
/home/student_server/.venvs/tianbao-memory/bin/python - <<'PY'
from huggingface_hub import snapshot_download
snapshot_download(
    repo_id="Qwen/Qwen3-Embedding-0.6B",
    revision="main",
    local_dir="/home/student_server/models/Qwen3-Embedding-0.6B",
)
PY
```

模型目录可由环境变量覆盖：

```bash
export TIANBAO_EMBEDDING_MODEL=/home/student_server/models/Qwen3-Embedding-0.6B
export TIANBAO_EMBEDDING_LOCAL_ONLY=1
```

模型文件约 1.2GB；加载后 CPU 进程常驻内存实测约 4.2GB（含 torch）。
默认设备为 CPU，避免擅自占用共享 GPU。

## 5. 配置项

### 5.1 SQLite

| 变量 | 默认值 | 说明 |
|---|---|---|
| `TIANBAO_MEMORY_DB` | `data/memory/tianbao_memory.db` | 权威记忆数据库 |

### 5.2 Embedding

| 变量 | 默认值 | 说明 |
|---|---|---|
| `TIANBAO_EMBEDDING_MODEL` | `Qwen/Qwen3-Embedding-0.6B` | 本地目录或 HF ID |
| `TIANBAO_EMBEDDING_DEVICE` | `cpu` | `cpu` / `cuda:0` 等 |
| `TIANBAO_EMBEDDING_MAX_LENGTH` | `512` | 最大 token 长度 |
| `TIANBAO_EMBEDDING_BATCH_SIZE` | `8` | 批量大小 |
| `TIANBAO_EMBEDDING_DTYPE` | `auto` | `float32/float16/bfloat16` |
| `TIANBAO_EMBEDDING_LOCAL_ONLY` | `0` | 仅使用本地缓存 |
| `TIANBAO_EMBEDDING_CACHE_DIR` | HF 默认 | 模型缓存路径 |
| `TIANBAO_EMBEDDING_QUERY_INSTRUCTION` | 内置中文记忆检索指令 | 查询指令；空字符串可关闭 |

### 5.3 Qdrant

| 变量 | 默认值 | 说明 |
|---|---|---|
| `TIANBAO_QDRANT_MODE` | `auto` | `auto/local/http` |
| `TIANBAO_QDRANT_LOCAL_PATH` | `data/memory/qdrant_local` | Local 模式路径 |
| `TIANBAO_QDRANT_URL` | 空 | 远程 Qdrant HTTP URL |
| `TIANBAO_QDRANT_API_KEY` | 空 | 远程鉴权；不要提交 |
| `TIANBAO_QDRANT_COLLECTION` | `tianbao_memories` | collection 名称 |

Qdrant 模式优先级由 `VectorMemoryConfig` 统一决定：

- `TIANBAO_QDRANT_MODE=http`：必须提供 URL。
- `TIANBAO_QDRANT_MODE=local`：使用 Local 路径，即使环境里残留 URL。
- `auto`：有 URL 时使用 HTTP，否则使用 Local。
- 显式 HTTP URL 在 auto 模式下优先于残留的 Local 路径。
- API Key 不会出现在配置摘要、日志或 repr 中；URL 中的用户名/密码/query 会被脱敏。

### 5.4 Worker

| 变量 | 默认值 | 说明 |
|---|---|---|
| `TIANBAO_OUTBOX_BATCH_SIZE` | `20` | 每批领取事件数 |
| `TIANBAO_OUTBOX_LEASE_SECONDS` | `60` | 锁/事件租约 |
| `TIANBAO_OUTBOX_HEARTBEAT_SECONDS` | `20` | 心跳间隔，必须小于 lease |
| `TIANBAO_OUTBOX_LOCK_RETRY_SECONDS` | `0.5` | 同一记忆锁忙时的重试延迟 |
| `TIANBAO_OUTBOX_MAX_ATTEMPTS` | `5` | 最大尝试次数 |
| `TIANBAO_OUTBOX_RETRY_BASE_SECONDS` | `2` | 指数退避基数 |
| `TIANBAO_OUTBOX_RETRY_MAX_SECONDS` | `300` | 退避上限 |
| `TIANBAO_VECTOR_POLL_SECONDS` | `1` | 无事件时的轮询间隔 |

Worker CLI 的显式参数会覆盖环境变量；两者最终都经过同一份配置校验。

注意：Qdrant Local 使用本地文件锁，同一路径通常只能由一个进程打开。不要把
Worker 和另一个 Local 查询进程同时指向同一个本地路径；需要并发服务时使用
Docker/远程 Qdrant。

## 6. Qdrant 服务

### 6.1 当前：Qdrant Local

无需启动独立服务。Adapter 会自动创建：

```text
data/memory/qdrant_local/
```

该目录已被 `.gitignore` 忽略。

### 6.2 未来：Docker Compose

`deploy/memory/docker-compose.yml` 固定镜像：

```text
qdrant/qdrant:v1.20.2
```

绑定：

```text
127.0.0.1:6333
127.0.0.1:6334
```

启动：

```bash
cd deploy/memory
docker compose up -d
docker compose ps
curl -fsS http://127.0.0.1:6333/healthz
```

停止但保留数据：

```bash
docker compose down
```

切换到服务器模式：

```bash
export TIANBAO_QDRANT_URL=http://127.0.0.1:6333
unset TIANBAO_QDRANT_LOCAL_PATH
```

当前服务器没有 Docker，因此没有执行上述启动命令。

### 6.3 无 Docker 时的服务化选择

1. **推荐**：在目标主机安装 Docker/Compose，运行上面的固定版本容器。
2. **不修改系统**：可以把 Qdrant 源码仓库提供的官方 standalone 二进制解压到
   用户目录，再以 loopback + 独立数据目录运行。该方式不经过本次未授权的系统
   安装，但需要单独确认下载来源和执行权限。
3. 也可以连接另一台机器上的 Qdrant HTTP 服务。

当前环境 **没有实际运行 HTTP Qdrant**；HTTP 模式代码和门控测试已加入，但不能
把 Qdrant Local 测试冒充为远程 HTTP 集成测试。

### 6.4 预检

在启动 Worker 前运行只读预检：

```bash
/home/student_server/.venvs/tianbao-memory/bin/python \
  scripts/memory_vector_preflight.py
```

它会检查：

- qdrant-client / torch / transformers 是否在当前解释器可用；
- 模型目录是否存在；
- SQLite 是否存在、schema 是否匹配、outbox 是否有 failed；
- Qdrant 模式：
  - HTTP：真实调用服务 `get_collections`，检查 collection 和 point 数；
  - Local：只检查可创建/可写路径，不打开文件锁，避免影响正在运行的 Worker。

预检不会迁移数据库、创建 collection、加载模型或写入记忆。

## 7. 写入第一条记忆并同步

示例：

```python
from core.memory.memory_store import MemoryStore

store = MemoryStore()
memory = store.add_memory(
    owner_id="zaizai",
    type="preference",
    content="仔仔喜欢吃草莓蛋糕",
    source_message_id="chat_0001",
    importance=0.8,
    status="active",   # 日常语义检索默认只使用 active
)
print(memory["memory_id"])
```

注意：`MemoryStore.add_memory` 默认 status 是 `candidate`。默认语义检索只接受
`active`；如果希望日常对话检索到该记忆，需要显式设为 `active`，或通过更新
状态激活。

运行 Worker：

```bash
export TIANBAO_MEMORY_DB=/home/student_server/Qtt/tianbao/data/memory/tianbao_memory.db
export TIANBAO_EMBEDDING_MODEL=/home/student_server/models/Qwen3-Embedding-0.6B
export TIANBAO_EMBEDDING_DEVICE=cpu
export TIANBAO_EMBEDDING_LOCAL_ONLY=1
export TIANBAO_QDRANT_MODE=local
export TIANBAO_QDRANT_LOCAL_PATH=/home/student_server/Qtt/tianbao/data/memory/qdrant_local

/home/student_server/.venvs/tianbao-memory/bin/python \
  scripts/memory_vector_preflight.py

/home/student_server/.venvs/tianbao-memory/bin/python \
  scripts/memory_vector_worker.py --once
```

Worker 启动时会打印脱敏后的配置摘要、Embedding 信息、Qdrant health 和每批事件
计数；不会打印记忆正文。

常驻运行：

```bash
/home/student_server/.venvs/tianbao-memory/bin/python \
  scripts/memory_vector_worker.py
```

`Ctrl-C` 或 `SIGTERM` 会优雅停止。脚本每批只打印计数，不打印记忆正文。

## 8. 中文语义检索

```python
from core.memory.embedding_service import Qwen3EmbeddingService
from core.memory.memory_retriever import MemoryRetriever
from core.memory.memory_store import MemoryStore
from core.memory.qdrant_adapter import QdrantVectorIndexAdapter

store = MemoryStore()
embedding = Qwen3EmbeddingService(
    "/home/student_server/models/Qwen3-Embedding-0.6B",
    device="cpu",
    local_files_only=True,
)
adapter = QdrantVectorIndexAdapter.from_local(
    "data/memory/qdrant_local",
    embedding,
    collection_name="tianbao_memories",
)
retriever = MemoryRetriever(store, embedding, adapter)

results = retriever.search_memories(
    "仔仔喜欢什么甜点？",
    owner_id="zaizai",
    top_k=5,
)
for result in results:
    print(result.memory["content"], result.score, result.stale_index)
```

安全规则：

1. `owner_id` 必须由上层认证上下文提供，不能从聊天文本推断。
2. Qdrant 查询强制带 owner 过滤。
3. 每个结果回查 SQLite，并再次校验 owner/status/scope。
4. 默认只返回 `active`。
5. `candidate` / `archived` / 已删除 / 其他主人的记忆被丢弃。
6. 返回 SQLite 最新正文，不信任 Qdrant payload 中的旧内容。
7. `scope=shared` 当前仍必须满足 owner 隔离。

## 9. Hybrid RAG 基础版

代码：

```text
core/memory/hybrid_retriever.py
```

组成：

- Qdrant 语义召回
- SQLite FTS5 trigram 关键词召回
- RRF 融合（默认 `k=60`，semantic 权重 1.0，keyword 权重 0.7）
- owner/status/scope 二次校验
- Top-K

示例：

```python
from core.memory.hybrid_retriever import HybridMemoryRetriever

hybrid = HybridMemoryRetriever(store, embedding, adapter)
results = hybrid.search_memories(
    "仔仔喜欢什么甜点？",
    owner_id="zaizai",
    top_k=5,
)
for result in results:
    print(result.memory["content"], result.sources, result.score)
```

限制：

- FTS5 使用 `trigram`，三字及以上中文片段可匹配。
- 少于 3 个汉字的查询（例如“甜点”）无法命中 trigram 关键词索引，但仍可走语义检索。
- 关键词索引按查询临时构建，最多处理 `max_memories`（默认 2000）条当前有效记忆。
- 未实现 Reranker、查询改写、持久化 FTS 索引和高级中文分词。

## 10. 真实端到端验证

已执行真实 Qwen3-Embedding + Qdrant Local：

```text
仔仔喜欢吃草莓蛋糕 → 查询“仔仔喜欢什么甜点？”
结果第一条为“仔仔喜欢吃草莓蛋糕”
猪猪的“猪猪喜欢喝热牛奶”不会出现在仔仔的结果中
```

真实测试命令：

```bash
TIANBAO_RUN_REAL_EMBEDDING_TESTS=1 \
TIANBAO_RUN_REAL_VECTOR_E2E=1 \
TIANBAO_EMBEDDING_MODEL=/home/student_server/models/Qwen3-Embedding-0.6B \
TIANBAO_EMBEDDING_LOCAL_ONLY=1 \
TIANBAO_EMBEDDING_DEVICE=cpu \
/home/student_server/.venvs/tianbao-memory/bin/python -m unittest \
  tests.test_memory_embedding.RealQwen3EmbeddingTests \
  tests.test_memory_e2e.RealQwenQdrantE2ETests -v
```

实际结果：

```text
Ran 4 tests in 11.495s
OK
```

快速 Smoke Test：

```bash
TIANBAO_EMBEDDING_LOCAL_ONLY=1 \
/home/student_server/.venvs/tianbao-memory/bin/python \
  scripts/memory_vector_smoke.py \
  --model /home/student_server/models/Qwen3-Embedding-0.6B \
  --device cpu
```

该脚本默认使用临时 SQLite 和临时 Qdrant Local 路径，不会触碰生产数据库。
输出包括 semantic、other_owner、hybrid 和 `SMOKE_OK`。

## 11. 自动化测试

单元/Fake 测试（基础环境也可运行）：

```bash
python -m unittest \
  tests.test_memory_forgetting \
  tests.test_memory_store \
  tests.test_memory_vector_outbox \
  tests.test_memory_embedding \
  tests.test_memory_retriever \
  tests.test_memory_hybrid_retriever \
  tests.test_memory_vector_runtime -v
```

Qdrant Local + E2E：

```bash
/home/student_server/.venvs/tianbao-memory/bin/python -m unittest \
  tests.test_memory_qdrant_adapter \
  tests.test_memory_e2e -v
```

真实模型：

```bash
TIANBAO_RUN_REAL_EMBEDDING_TESTS=1 \
TIANBAO_RUN_REAL_VECTOR_E2E=1 \
TIANBAO_EMBEDDING_MODEL=/home/student_server/models/Qwen3-Embedding-0.6B \
TIANBAO_EMBEDDING_LOCAL_ONLY=1 \
/home/student_server/.venvs/tianbao-memory/bin/python -m unittest \
  tests.test_memory_embedding.RealQwen3EmbeddingTests \
  tests.test_memory_e2e.RealQwenQdrantE2ETests -v
```

真实 HTTP Qdrant（需要先启动独立 Qdrant 服务）：

```bash
TIANBAO_TEST_QDRANT_URL=http://127.0.0.1:6333 \
/home/student_server/.venvs/tianbao-memory/bin/python -m unittest \
  tests.test_memory_qdrant_adapter.QdrantHTTPAdapterTests -v
```

当前服务器没有 Docker，也没有实际启动 HTTP Qdrant，因此该命令在本次环境中
未执行；对应的测试类会在没有 URL 时明确 skip。

所有真实测试使用临时数据库和独立测试 collection。

## 12. 实测性能（本服务器，CPU）

以下为实际测量，不是估算：

- 模型：Qwen3-Embedding-0.6B
- 设备：CPU
- 维度：1024
- 加载耗时：约 3.0–7.5 秒（受系统负载影响）
- 4 条中文文档批量编码：约 0.42 秒
- 单条查询编码：约 0.25–0.34 秒
- 3 条记忆完整同步：约 0.60 秒
- 语义检索（query embedding + Qdrant Local + SQLite 回查）：
  - 5 次：0.2705 / 0.2580 / 0.2673 / 0.2708 / 0.2527 秒
  - 平均约 0.264 秒
- 进程最大 RSS：约 4.2GB（含 torch + 模型）
- Smoke Test 总墙钟时间：约 11.7 秒（含模型加载）

未测量 GPU 模式性能。当前未使用 GPU。

## 13. 备份、恢复与索引重建

### SQLite（权威）

停止写入进程后复制 `.db`、`-wal`、`-shm`，或使用 SQLite backup API：

```bash
sqlite3 data/memory/tianbao_memory.db \
  ".backup '/path/to/tianbao_memory_backup.db'"
```

### Qdrant

Qdrant 是可重建索引，不是权威数据。备份策略：

- Local 模式：停止访问该路径后复制 `data/memory/qdrant_local/`
- Docker：停止容器后复制 `deploy/memory/qdrant_storage/`
- 索引损坏或丢失时，从 SQLite 重建

### 从 SQLite 重建 Qdrant

先排队：

```bash
/home/student_server/.venvs/tianbao-memory/bin/python \
  scripts/memory_vector_reindex.py \
  --db /home/student_server/Qtt/tianbao/data/memory/tianbao_memory.db
```

再运行 Worker：

```bash
/home/student_server/.venvs/tianbao-memory/bin/python \
  scripts/memory_vector_worker.py --db ... --qdrant-local-path ...
```

`memory_vector_reindex.py` 只读取 SQLite 并写 outbox，不修改记忆正文。
归档记忆会入队 delete，活跃记忆入队 upsert。

如果 Qdrant 中可能存在已从 SQLite 硬删除、但没有留下 delete 事件的孤儿向量，
建议先使用新的 collection 名称（或在专用测试环境重建 collection），再运行
reindex。仅对旧 collection 执行 upsert/delete 不能清理未知孤儿 point。

## 14. 停止与清理

- Qdrant Local：没有独立服务；进程退出即释放文件锁。
- Worker：`Ctrl-C` 或 `SIGTERM`，会尽量完成当前事件并释放未处理事件。
- Docker Qdrant：`cd deploy/memory && docker compose down`（保留数据）。
- 测试数据：临时目录自动删除；真实测试使用独立 collection。
- 不要删除生产 `data/memory/tianbao_memory.db` 或正式 Qdrant collection。
- 若清理专用测试 collection，请先确认名称不是生产名称。

## 15. 常见问题

### `ModuleNotFoundError: qdrant_client` / `transformers` / `torch`

使用了错误的 Python。请用：

```bash
/home/student_server/.venvs/tianbao-memory/bin/python
```

### 模型加载失败

确认：

```bash
test -f /home/student_server/models/Qwen3-Embedding-0.6B/model.safetensors
```

并设置：

```bash
export TIANBAO_EMBEDDING_MODEL=/home/student_server/models/Qwen3-Embedding-0.6B
export TIANBAO_EMBEDDING_LOCAL_ONLY=1
```

### Qdrant Local 文件锁

同一路径只能有一个进程打开。关闭其他 Worker/脚本，或改用 Docker/远程 Qdrant。

### 检索不到刚写入的记忆

- 默认只召回 `active`；`candidate` 不返回。
- 确认 Worker 已完成该记忆的 outbox 事件。
- 确认查询的 `owner_id` 与记忆一致。
- 检查 Qdrant collection 是否指向同一个路径/collection 名称。

### 向量维度不匹配

collection 的向量维度与当前模型/配置不一致。不要混用 collection；使用新 collection
名称并重建，或删除专用测试 collection 后重来。

### 中文短词关键词召回不到

FTS5 trigram 不支持少于 3 个汉字的匹配；语义检索仍可用。见 Hybrid RAG 限制。

### Worker 重试

查看 outbox 状态（只读 SQL）：

```sql
SELECT event_id, memory_id, operation, status, attempts, last_error, next_retry_at
FROM memory_vector_outbox
ORDER BY event_id DESC
LIMIT 20;
```

不要手动把事件改成 completed；需要重排时使用 rebuild 脚本。

## 16. 安全边界

- 所有 Embedding 都在本机执行，不向外部云 API 发送记忆正文。
- Qdrant payload 只存 owner/status/scope/importance/content_version 等元数据，不存正文。
- 默认 Qdrant 只绑定 127.0.0.1。
- 不硬编码 API Key。
- 不修改 MiniCPM/TTS 启动脚本。
- 测试不触碰正式记忆 DB / collection。
- 向量库故障不会删除 SQLite 记忆。
- RAG 召回必须回查 SQLite；这条规则不能因为 Qdrant 过滤而省略。

## 17. 当前未完成

- 本机没有 Docker，未实际启动远程 Qdrant 服务。
- HTTP Qdrant 的 Adapter/配置/预检/门控测试已实现，但真实 HTTP 集成未执行。
- 未使用 GPU 运行 Embedding（CPU 已验证）。
- 未实现 Reranker。
- 未实现持久化 FTS 索引、中文分词、记忆相关性训练。
- 未实现自动记忆提取、夜间整理、与 MiniCPM 对话服务的正式接入。
- Qdrant Local 不是多进程服务；并发生产建议 Docker/远程 Qdrant + 单一 Worker。
- 尚未实现常驻进程管理（systemd/supervisor）和自动对账调度。

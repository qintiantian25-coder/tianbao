# 阗宝 · 服务部署与日常运维手册

版本 1.0｜2026-11-27｜仅推理、语音、机器人应用与运维

> 本手册不收录 LoRA、QLoRA、全参微调、训练语料和训练引擎。根据历史部署记录整理，不是服务器实时资产扫描。历史成功 ≠ 当前在线；候选路径及恢复命令需先核实，所有命令默认在远程 Linux/WSL 服务器执行。

## 01｜服务总览与入口速查

服务器根目录：`/home/student_server`。模型服务统一使用本机回环地址，当前为借用的双 RTX 3090 主机（24 GiB/卡，无 NVLink）。

| 服务 | 端口 | 历史工程位置 | 证据状态 |
|---|---|---|---|
| 普通 MiniCPM vLLM | 8025 | `llm/MiniCPM/` | 历史实测成功 |
| 三阶段 vLLM-Omni | 8025 | `llm/MiniCPM-Omni/` | 历史实测成功；曾初始化失败 |
| 独立 TTS 网关 | 8030 | `llm/MiniCPM-Omni/tianbao_tts/` | 历史缓存实测；11-27 不通 |
| 阗宝 Web / Flask 聊天 | 8091 | `Qtt/tianbao/`；另有隔离聊天测试 | 11-24 隔离接口实测 |
| P0-01 基础后端 | 8000 | `TianBao_P0_01/`（位置待确认） | 早期交付方案 |
| P0-01 Vue/Vite | 5173 | `TianBao_P0_01/frontend/` | 可选开发控制台 |

8026 曾作为人格对照服务端口记录，属于微调评测范围，本手册不展开；检查端口时保留它以避免冲突。8091 是历史 Flask 聊天测试端口，不保证等于主 Web 最新端口。

**核心依赖关系**

- 普通聊天：浏览器 → 阗宝 Flask `/api/chat` → 8025 普通 vLLM → 文本。
- 端到端 Omni：输入 → Thinker（GPU 0）→ Talker（GPU 1）→ Token2Wav（GPU 1）→ 音频；统一 8025。
- 阗宝语音：前端 → Web TTS 代理 → 8030 网关 → 缓存或可用语音后端（历史依赖 Omni 8025）。失败时浏览器语音回退。

**关键路径**

```bash
/home/student_server/models/MiniCPM-o-4_5
/home/student_server/llm/.venv
/home/student_server/llm/.venv-omni
/home/student_server/llm/MiniCPM/start.sh
/home/student_server/llm/MiniCPM-Omni/start.sh
/home/student_server/Qtt/tianbao
```

## 02｜普通 MiniCPM 文本与多模态推理

历史配置：vLLM 0.28.0+cu129，模型 ID `minicpm-o-4_5`，GPU 0 单卡，TP=1，dtype auto，历史显存利用率设置 0.92，host 127.0.0.1，port 8025，trust_remote_code、enforce_eager。11-24 实测 max_model_len=2048、max_num_batched_tokens=2048、max_num_seqs=1；较早 4096 配置不作为最新默认。普通服务曾通过图像及音频输入测试，但不等于可输出神经 TTS 或实时全双工语音。

**启动（确认 8025 无占用、GPU 空闲后）**

```bash
cd /home/student_server/llm/MiniCPM
nvidia-smi
ss -lntp | grep ':8025' || true
sed -n '1,180p' start.sh
bash start.sh
```

另开终端，等待服务实际启动完成后检查：

```bash
curl -fsS http://127.0.0.1:8025/health
curl -fsS http://127.0.0.1:8025/v1/models
```

`/health` 成功响应可能为空；`/v1/models` 应返回真实模型 ID。使用返回值而非盲目猜测名称。历史测试为 `minicpm-o-4_5`。

**中文对话测试**

```bash
curl -fsS --max-time 120 \
  http://127.0.0.1:8025/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"minicpm-o-4_5","messages":[{"role":"user","content":"你好，请用中文介绍自己。"}],"max_tokens":128,"stream":false}'
```

**日志与已知限制**

```bash
cd /home/student_server/llm/MiniCPM
ls -lt logs/start_*.log | head
# 将实际日志名替换为最新一次的文件
# tail -n 80 logs/start_YYYYMMDD_HHMMSS.log
find . -maxdepth 3 -path '*/minicpm_tests/run.sh'
```

历史测试套件 `minicpm_tests/run.sh` 验证 health、models、中文对话；准确目录先 find。Realtime WebSocket 曾未暴露；不要把普通 `/v1/chat/completions` 当成实时语音接口。启动慢时先看加载、warmup 和实际报错，不要重复启动多个模型进程。

## 03｜三模型语音联动（vLLM-Omni）

工程 `/home/student_server/llm/MiniCPM-Omni`，历史环境 `/home/student_server/llm/.venv-omni`（不是必须位于工程内部）。配置 `config/minicpmo_4_5_2gpu.yaml`。三阶段共享同一服务端口 8025，不是三个独立 HTTP 服务。

| 阶段 | 历史设备 | 功能 |
|---|---|---|
| Stage 0 / Thinker | GPU 0 | 多模态理解与语言生成 |
| Stage 1 / Talker | GPU 1 | 语言信息转语音 token |
| Stage 2 / Token2Wav | GPU 1 | 将语音 token 转音频波形 |

Token2Wav 权重历史日志位置：`/home/student_server/models/MiniCPM-o-4_5/assets/token2wav`。11-14 曾生成 `tests/results/first_voice.wav`（历史记录 222764 bytes、24 kHz）；另一次启动存在 EngineCore / Orchestrator 初始化失败。先确认当前配置，不把失败记录当成功。

**启动与检查**

```bash
cd /home/student_server/llm/MiniCPM-Omni
ss -lntp | grep ':8025' || true
nvidia-smi
ls -l start.sh config/minicpmo_4_5_2gpu.yaml
sed -n '1,180p' start.sh
# 确认普通 vLLM 已正常退出、两卡可用后：
bash start.sh
```

另开终端检查 `/health`、`/v1/models`，确认三个 Stage 都初始化完毕、Orchestrator ready、API server startup complete。仅 HTTP 健康通过仍不代表音频生成成功。

**文本+音频联合请求（历史接口候选，先核实版本）**

```bash
cd /home/student_server/llm/MiniCPM-Omni
mkdir -p tests/results
curl -fsS --max-time 300 \
  http://127.0.0.1:8025/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"minicpm-o-4_5","messages":[{"role":"user","content":"你好，请温柔地介绍自己。"}],"modalities":["text","audio"],"chat_template_kwargs":{"enable_thinking":false,"use_tts_template":true},"max_tokens":256,"stream":false}' \
  -o tests/results/three_stage_response.json
```

## 04｜Omni 音频保存与 TTS 网关恢复

接上页：以下解码示例适用于响应确实存在 `message.audio.data` 的版本。若未返回该字段，先检查响应结构和现有测试脚本，不能声称语音成功。历史样例为 WAV；用 wave 校验格式，不把任意字节冒充 WAV。

```bash
cd /home/student_server/llm/MiniCPM-Omni
python - <<'PY'
import base64, json, io, wave
from pathlib import Path
p = Path('tests/results')
m = json.loads((p/'three_stage_response.json').read_text())
m = m['choices'][0]['message']
print('Text:', m.get('content'))
a = m.get('audio') or {}
assert a.get('data'), 'No audio.data: inspect API response'
b = base64.b64decode(a['data'], validate=True)
with wave.open(io.BytesIO(b), 'rb') as w:
    print('WAV:', w.getframerate(), w.getnframes())
(p/'three_stage_test.wav').write_bytes(b)
PY
```

### 8030 独立 TTS 网关

历史候选入口：`/home/student_server/llm/MiniCPM-Omni/tianbao_tts/server.py`。它提供统一语音合成、音色选择、情绪和缓存，并非第四个 GPU 大模型。历史依赖 8025 语音后端；若 8025 是普通文本 vLLM，网关缓存未命中时不应假设能够正常合成。

11-27 最近历史记录：8030 连接被拒绝；Web `/api/tts/status` 与此前 `/api/tts/voices` 返回 503；浏览器语音回退生效。远程神经 TTS 此次未重新验证。最新版启动脚本未取得，禁止把 8025 的 `start.sh` 当作 8030 启动器。

**先定位真正的启动入口（只读）**

```bash
cd /home/student_server/llm/MiniCPM-Omni
find . -maxdepth 3 -type f \
  \( -name '*.sh' -o -name '*server*.py' \) -print
find voices -maxdepth 3 -type f -print 2>/dev/null
if [ -f tianbao_tts/server.py ]; then
  grep -nE '8030|app.run|__main__|cache|/tts|/ready' \
    tianbao_tts/server.py | head -80
fi
```

若源码明确含 `__main__` 及 8030 监听配置，可按其 README 或启动脚本运行；不要凭文件名猜启动参数。检查实际 Python 环境与依赖，不重新安装或覆盖既有环境。服务启动后再按下一页验收。

## 05｜音色、缓存与 TTS 接口验收

| 历史接口 | 作用 |
|---|---|
| GET `/health/live` | 进程存活 |
| GET `/ready` | 下游语音服务就绪 |
| GET `/status` | 服务状态 |
| GET `/voices` | 已发现音色 |
| POST `/tts` | 合成音频或返回缓存 |

上述为历史接口设计，需核实当前代码是否仍保留。测试时保存 HTTP 状态和响应头，不用单一 200 代表完整链路成功。

```bash
for p in health/live ready status voices; do
  echo "=== $p ==="
  curl -sS --max-time 5 -i "http://127.0.0.1:8030/$p"
done
```

**参考音色**：历史御姐音 ID `yujie_v1`，参考文件 `voices/yujie_v1/reference.wav`，由约 6.03 秒原始片段整理为约 20 秒参考；当时听感满意。历史设计为 `voices/<voice_id>/reference.wav` 与 `voice.json`。秦彻音色是新增需求，`qinche_v1` 仅候选标识，未确认参考文件已存在或已可用。使用有授权的声音素材，不把浏览器音色冒称克隆音色。

**缓存测试：同一 text + emotion + voice 两次请求**

```bash
cd /home/student_server/llm/MiniCPM-Omni
mkdir -p tests/results
for i in 1 2; do
  curl -fsS --max-time 300 \
    http://127.0.0.1:8030/tts \
    -H 'Content-Type: application/json' \
    -d '{"text":"主人，今天也要开心哦！","emotion":"happy"}' \
    -D "tests/results/tts_$i.headers" \
    -o "tests/results/tts_$i.wav" || break
  grep -iE 'content-type|x-tianbao-cache' \
    "tests/results/tts_$i.headers" || true
  file "tests/results/tts_$i.wav"
done
```

先用 `/voices` 确认默认音色和请求字段；若版本支持 `voice` 参数，再显式指定 `yujie_v1`。历史同一组合首次 MISS、再次 HIT；如果已缓存，两次均 HIT 是正常的。确认输出可播放且音色正确。缓存为 WAV/JSON，实际目录待源码核实；Omni speaker cache 历史路径 `~/.cache/vllm-omni/speakers` 与网关文本缓存是不同概念。1000/10000 常用词预缓存是规划，并未确认生成完毕。更换参考音、模型或合成参数应隔离缓存版本，不盲目清空。

## 06｜阗宝 Web 后端、前端与状态模块

项目：`/home/student_server/Qtt/tianbao`，仓库 `qintiantian25-coder/tianbao`。历史主应用 `app_web.py`。早期隔离聊天候选包 `tianbao_chat_v01.zip`，包含 `backend/chat_api.py`、`backend/chat_policy.py` 和测试。11-24 的隔离实例 8091 `/api/chat` 返回 HTTP 200、`executed:false`、`source:llm`；后续主 Web 仍需核实实际监听端口和启动方式。

```bash
cd /home/student_server/Qtt/tianbao
git status --short --branch
git log -1 --oneline
find . -maxdepth 2 -type f \
  \( -name '*.sh' -o -name 'app_web.py' -o -name 'README*' \)
grep -nE 'app.run|8091|PORT|__main__' app_web.py
ss -lntp | grep -E ':8091|:8025|:8030' || true
```

历史聊天环境变量 `TIANBAO_LLM_MODEL=minicpm-o-4_5`。先查 `/v1/models`，再设置该变量，使用仓库已确认的启动方式。只有源码明确支持时才使用 `python app_web.py`；不假定默认端口。历史调用如下（主 Web 如果另有端口，请替换）：

```bash
curl -fsS --max-time 120 http://127.0.0.1:8091/api/chat \
  -H 'Content-Type: application/json' \
  -d '{"message":"今天有点累，不需要建议，陪我聊两句"}'
```

| 历史路由 | 用途 |
|---|---|
| GET `/api/state` | 当前情绪、状态读取 |
| POST `/api/touch` | 调试/真实触摸事件入口，按当前 schema 调用 |
| GET `/api/companion/request` | 陪伴邀请状态（只读） |
| GET `/api/companion/session` | 陪伴会话状态（只读） |
| POST `/api/chat` | 聊天，历史版本不执行真实工具 |
| GET `/api/tts/status`、`/api/tts/voices` | Web 语音代理状态及音色列表 |

核心历史模块：`emotion_v01.py`、`time_emotion.py`、`social.py`、`core/state_dynamics.py`、`CompanionRequestTracker`（300 秒邀请）、`CompanionSession`（首次计数为 1，后续互动累加）。前端语音记录：`backend/tts_proxy.py`、`static/remote-tts.js`、VoiceController、SpeechBubble、RobotView；服务故障时切换浏览器语音，并反馈服务状态。真实麦克风、摄像头、声纹识别、实体执行和长记忆 RAG 不应因调试按钮或聊天成功就视为已上线。

## 07｜早期 P0-01 与日常启动顺序

早期 P0-01 是另一套 FastAPI 仿真基础工程，并非当前 Flask 入口。原 README 推荐 Python 3.10+，包括 JSON 人格配置、WebSocket 事件推送、零构建控制台、Vue/Vite 前端和只读环境采集。路径在当前服务器是否保留未知；先定位目录。仅在需要恢复早期版本且环境已准备好时运行：

```bash
# 在确认存在的 TianBao_P0_01 目录中
source .venv/bin/activate
python -m pytest -q
python -m uvicorn server.app:app --host 127.0.0.1 --port 8000
# 浏览器 /console；API 文档 /docs；健康 /api/v1/health
```

可选 Vue 控制台：进入 `frontend`，在依赖已安装时 `npm run dev`（历史 5173，代理 8000 的 /api 和 /ws）。不要为启动主 Flask 重新安装这套早期依赖。

**每天启动前：只读检查**

```bash
hostname; free -h; df -h /home/student_server
nvidia-smi
ss -lntp | grep -E ':(5173|8000|8025|8026|8030|8091)\b' || true
for d in MiniCPM MiniCPM-Omni; do
  echo "=== $d ==="
  ls -l "/home/student_server/llm/$d/start.sh"
done
```

**按使用场景选择，不要全部同时开**

| 场景 | 推荐启动顺序 |
|---|---|
| 调试网页与情绪 | Web；模型缺失时保留离线功能 |
| 普通聊天 | 普通 vLLM 8025 → Web |
| 三阶段联合语音 | Omni 8025（双卡）→ 直接音频验收 |
| 网页神经语音 | 确认可用的语音后端 → 8030 → Web → 浏览器验收 |

普通 vLLM 和 Omni 同占 8025，默认二选一。普通服务占 GPU 0，Omni 历史使用双卡，不能仅改端口就保证显存足够。借用服务器不盲目杀其他用户进程、不修改 GPU 功耗设置。停止时优先在所属终端 Ctrl+C 或用该服务自己的停止脚本；后台进程先确认 PID/属主/命令，再正常停止。不要 `pkill -f python` 或清理所有 GPU 进程。

**远程访问（在自己电脑执行，替换地址）**

```bash
ssh -N -L 8091:127.0.0.1:8091 \
  student_server@YOUR_SERVER_HOST
```

浏览器访问本机 8091；按实际 Web 端口修改两侧。默认仅回环监听，不将无认证机器人控制接口直接暴露至公网。

## 08｜排障、验收与归档

| 现象 | 排查顺序 |
|---|---|
| 8025 拒绝连接 | ss → 启动脚本 → 最新日志 → GPU 资源 |
| 8025 返回错误模型 | /v1/models → 启动参数 → Web 环境变量 |
| Omni Stage 初始化失败 | 查首个实际异常 → 配置/环境/显存 → 重试；不要只看最后一行 |
| 有文本无音频 | 确认是 Omni → 请求 modalities → 响应结构 → Token2Wav |
| 8030 拒绝连接或 503 | 网关进程 → 真实启动入口 → /ready → 上游音频 |
| 缓存不命中 | 核对文本、情绪、音色、模型/参考版本及缓存目录 |
| 网页只有浏览器音色 | /api/tts/status → 8030 /ready → 合成请求 → 前端回退状态 |
| 对话 503 | 8025 health/models → 模型 ID → 代理日志/超时 |
| GPU 显存不足/过热 | nvidia-smi → 自己的服务资源 → 停止冲突任务；不要绕过保护 |

**每次恢复后的最小验收**：记录日期、Git commit、启动脚本、环境版本、模型 ID、端口、GPU、文本请求 HTTP 状态、音频可播放性、缓存 HIT/MISS、前端回退是否正确。延迟应区分 LLM、TTS、传输、播放；端到端测量记录实际条件，不混用不同版本。日志涉及聊天内容与声音素材时注意权限及脱敏。

**保留与补齐清单**

- 保留 `start.sh`、Omni YAML、模型目录、音色参考 WAV/JSON、缓存索引及成功音频样例；备份配置与仓库，不删除原权重。
- 待确认：8030 最新启动命令、实际网关 Python 环境、缓存根目录、音色列表、上游配置；主 Web 最新启动参数、监听端口与服务进程管理方式。
- 待验收：远程神经语音恢复、文本/音频联合回归、秦彻参考音色、端到端耗时与音色切换。真实 ASR、声纹、传感器、记忆及工具执行按各自项目阶段验收。

**记录来源与边界**

1. 11-14 普通 vLLM 启动日志《粘贴的文本 (1)(3).txt》：8025、模型 ID、2048 上下文配置。
2. 11-14 Omni 启动日志《粘贴的文本 (1)(6).txt》《粘贴的文本 (1)(7).txt》：失败与随后 Token2Wav 初始化、Omni 环境；音频成功及缓存结果来自历史对话记录。
3. 11-24《粘贴的文本 (1)(20261124-010237).txt》：8025 与隔离 Flask 8091、HTTP 200 及聊天源码；`tianbao_chat_v01.zip` 为早期候选模块。
4. 《README(20261107-161757).md》与《TianBao_Virtual_实施方案_v0.1.md》：P0-01 启动和控制台。
5. 11-15 至 11-27 阗宝项目历史对话：音色、缓存、Web 代理、最新 8030 故障与降级。未获取最新服务器完整文件，不保证候选命令和路径仍有效。

本次未连接、启动、停止或修改任何远程服务；命令为历史复现与日常诊断参考。后续实际恢复后请更新本手册版本。

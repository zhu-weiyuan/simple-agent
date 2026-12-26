# SimpleAgent

一个面向真实运行而非 Demo 演示的轻量 AI Agent 后端与 Web 工作台：基于 FastAPI + SSE 提供流式对话、工具调用、后台任务、多 Agent/A2A 接口与后端语音识别，内置 DSH 持久化状态机、幂等与韧性治理。前端采用 Apple 风格 2D 玻璃拟态界面。

[![CI Pipeline](https://github.com/zhu-weiyuan/simple-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/zhu-weiyuan/simple-agent/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.11%2B-blue.svg)](https://www.python.org/)

一个从零实现的轻量 Agent 运行时与 FastAPI 服务：交付物包含核心库（`src/my_agent/`，89 个 Python 文件）、FastAPI 服务（`app_prod.py`）、Web 工作台（`web/`）、评测脚本（`evals/`）与文档体系（`docs/`）。设计上参考了 strands-agents、Google A2A、LangGraph 与 AgentScope 的部分运行时理念。

## 架构总览与核心模块

| 模块 | 代码入口 | 职责 |
|---|---|---|
| Agent Runtime | `src/my_agent/agent.py` | Agent 主类、工具调用与运行入口 |
| QueryEngine | `src/my_agent/core/engine.py` | 异步对话主循环、工具护栏、上下文组装与 Token 预算控制 |
| Tool System | `src/my_agent/tools/`、`mcp_client.py` | 声明式工具注册与参数校验、内置工具、MCP 外部工具扩展 |
| Memory | `src/my_agent/memory/` | 记忆存储与检索 |
| Enhanced Pipeline | `src/my_agent/enhanced/` | 增强处理流水线、查询路由、引用与幻觉检测模块 |
| A2A 协议 | `src/my_agent/a2a.py`、`a2a_hub.py` | Agent-to-Agent 任务状态机、SQLite 持久化、指纹幂等与 HTTP 路由 |
| Graph 编排 | `src/my_agent/graph/` | 状态图、条件分支、循环与检查点编排 |
| Security | `src/my_agent/security/` | PII 脱敏、Prompt 注入防护与权限策略 |
| DSH 状态机 | `src/my_agent/dsh_state_machine.py` | 持久化任务状态、检查点与维护态任务 |
| 韧性 / 幂等 | `resilience.py`、`idempotency.py` | 超时/重试/熔断、Redis/SQLite 幂等与预算观测 |

## 核心能力（均已落地）

### 1. 对话、流式与交互控制
- `/api/chat` 同时支持普通 JSON 与 SSE 流式响应（`stream: true`）；支持多轮会话、`session_id` 续聊与 `user_id` 绑定。
- 提供显式中止与插话接口：`POST /api/cancel`、`POST /api/steer`。
- 非流式请求支持服务端 JSON Schema 契约约束（`response_schema`）；支持 `max_tokens_budget` 预算控制。
- 长会话上下文组装与压缩摘要（`context_assembler.py`、`compaction.py`），保留稳定前缀以降低缓存抖动。

### 2. 后端语音识别（不依赖 Chrome / Google 服务）
- Chrome 内置 Web Speech API 需连接 Google 服务，在部分网络下直接报“语音识别服务连接失败”。本项目改为**本地 Web Audio 采集 + 后端 ASR 识别**：
  1. 前端通过 Web Audio 采集 16 kHz 单声道 PCM16 音频；
  2. 上传到后端接口 `POST /api/voice/transcribe`（单次上限 60 秒）；
  3. 后端打包 WAV 后调用 SiliconFlow 的 OpenAI 兼容 ASR 接口，默认模型 `FunAudioLLM/SenseVoiceSmall`。
- 录音按钮状态随采集状态变化；失败时返回真实 HTTP 错误与中文原因，**绝不返回伪造的转写文本**。
- 相关配置（写入 `.env` 或环境变量均可）：`SILICONFLOW_API_KEY`（未设置时可回退复用 `EMBEDDING_API_KEY`）、`SILICONFLOW_ASR_MODEL`（默认 `FunAudioLLM/SenseVoiceSmall`）、`SILICONFLOW_BASE_URL`（默认 `https://api.siliconflow.cn/v1`）。

### 3. 工具循环、DSH 状态机与后台任务
- 工具注册、JSON Schema 参数校验与权限/风险分级（`src/my_agent/tools/`、`tool_protocol.py`）。
- DSH 持久化状态机（`dsh_state_machine.py`）：多步骤任务状态保存、事件记录、检查点与维护态任务。
- 后台任务 `/api/jobs`：查询、取消、读取增量输出；任务产物通过 `/api/artifacts/{artifact_id}` 读取与搜索。
- 跨平台进程存活探测使用 `psutil.pid_exists`（修复了 Windows 下 `os.kill(pid, 0)` 实为发送 `CTRL_C_EVENT`、导致测试进程自身收到 Ctrl+C 中断的问题，并配有平台专属回归测试）。

### 4. 模型韧性、幂等与运行时治理
- 模型请求超时、重试与熔断（`resilience.py`）；支持 OpenAI 兼容服务（本地 llama.cpp / Ollama / vLLM 或云端 API）。
- 请求幂等（`idempotency.py`）：支持 `redis`（默认）或 `sqlite` 后端与 TTL 配置；多租户/多实例场景支持 Redis Lua 原子操作（`fakeredis[lua]` 用于本地测试）。
- 成本、Token 预算与路由观测接口：`/api/costs`、`/api/budgets`、`/api/routing`；Prometheus 指标 `/api/metrics`。
- MCP 客户端接入（`mcp_client.py`，兼容标准 `mcpServers` 配置的 stdio / HTTP 工具）。

### 5. 前端工作台（Apple 风格 2D 玻璃拟态）
- `web/index.html`：玻璃半透明层（`backdrop-filter`）、柔和层级阴影、渐进式信息层次与交互动画；包含会话管理、流式输出、语音录制、任务与工具查看。
- `web/dashboard.html`：运行状态、模型连通与工具韧性（超时 / 重试 / 熔断）、成本与观测面板。
- `web/a2a.html`：A2A（Agent-to-Agent）任务接口调试页。
- 前端逻辑拆分出的纯函数模块配有 Node 原生测试（音频采集、会话消息队列、SSE 与 Markdown 解析）。

## 快速开始

### 环境要求
- Python 3.11+（CI 覆盖 Python 3.11 / 3.12）
- 可选：Redis（默认用于幂等存储；可切 `IDEMPOTENCY_BACKEND=sqlite` 免 Redis 运行）
- 一个 OpenAI 兼容模型服务；如需后端语音识别，需配置 `SILICONFLOW_API_KEY`

### 安装与配置

推荐使用仓库自带 `uv.lock` 的 `uv`：

```bash
git clone https://github.com/zhu-weiyuan/simple-agent.git
cd simple-agent
uv sync --frozen --extra dev
cp .env.example .env
```

或使用标准 pip：

```bash
pip install -e ".[dev]"
cp .env.example .env
```

编辑 `.env` 最小模型配置：

```dotenv
OPENAI_API_KEY=your-api-key
OPENAI_BASE_URL=http://localhost:11434/v1
OPENAI_MODEL=qwen2.5:7b

# 本地开发若不想开鉴权，请显式置空（.env.example 里默认占位值是非空字符串）
API_KEYS=
# 如启用鉴权：API_KEYS=your-key1,your-key2，并在请求头带 X-API-Key

# 免 Redis 本地运行可设：
IDEMPOTENCY_BACKEND=sqlite

# 语音输入（后端 ASR）
SILICONFLOW_API_KEY=your-siliconflow-key
```

> **鉴权说明**：`API_KEYS` 非空时，接口要求请求头 `X-API-Key`（或登录令牌）；`API_KEYS` 为空时不校验，仅限本地开发。生产部署必须设置 `API_KEYS` 和至少 32 位的强随机 `JWT_SECRET`。

### 启动服务

```bash
uvicorn app_prod:app --host 0.0.0.0 --port 8000
```

启动后访问：

| 地址 | 说明 |
|---|---|
| `http://localhost:8000` | 聊天工作台（玻璃拟态 UI） |
| `http://localhost:8000/dashboard` | 运行状态与可观测面板 |
| `http://localhost:8000/a2a.html` | A2A 任务接口页面 |
| `http://localhost:8000/docs` | OpenAPI 文档 |

CLI 命令行模式：

```bash
my-agent "列出当前目录中的文件"
```

Docker 启动（本地默认映射 8000 端口）：

```bash
docker compose up -d --build
```

## API 速览

| 接口 | 方法 | 说明 |
|---|---|---|
| `/api/chat` | POST | 对话请求（`stream` 控制 SSE / JSON） |
| `/api/cancel` | POST | 取消当前会话进行中的请求 |
| `/api/steer` | POST | 向进行中的会话插话 |
| `/api/voice/transcribe?sample_rate=16000` | POST | 上传 PCM16 音频做后端 ASR 转写 |
| `/api/sessions`、`/api/session/{id}` | GET | 会话列表与详情 |
| `/api/sessions/{session_id}/events` | GET | 会话事件流记录 |
| `/api/jobs`、`/api/jobs/{job_id}` | GET | 后台任务列表与状态 |
| `/api/jobs/{job_id}/cancel` | POST | 取消后台任务 |
| `/api/jobs/{job_id}/output` | GET | 读取任务输出 |
| `/api/artifacts/{artifact_id}` | GET | 任务产物元信息（`/content` 读内容） |
| `/api/tools` | GET | 当前注册工具清单 |
| `/a2a/messages` | POST | 提交 A2A 任务消息（支持幂等 `task_id`） |
| `/a2a/tasks`、`/a2a/tasks/{task_id}` | GET | 查询 A2A 任务列表与单个任务状态 |
| `/a2a/tasks/{task_id}/cancel` | POST | 协作式取消指定 A2A 任务 |
| `/api/metrics` | GET | Prometheus 指标 |
| `/healthz`、`/api/ready`、`/api/health` | GET | 存活、就绪与综合健康检查 |

示例请求：

```bash
# 非流式
curl -N http://localhost:8000/api/chat \
  -H "Content-Type: application/json" \
  -d '{"message":"介绍一下当前项目结构"}'

# 流式 SSE
curl -N http://localhost:8000/api/chat \
  -H "Content-Type: application/json" \
  -d '{"message":"列出当前目录文件","stream":true}'
```

## 文档导航

以下链接均已确认在仓库中存在（根目录 README 相对路径从仓库根解析）：

| 文档 | 说明 | 路径 |
|---|---|---|
| 学习指南 | 理解 Agent 运行时与模块设计 | [docs/LEARNING_GUIDE.md](docs/LEARNING_GUIDE.md) |
| 评测指南 | 运行离线 / 在线评测集 | [docs/EVALUATION_GUIDE.md](docs/EVALUATION_GUIDE.md) |
| 运维手册 | 部署与运行维护 | [docs/operations/README.md](docs/operations/README.md) |
| 源码地图 | 模块级代码导读 | [src/my_agent/README.md](src/my_agent/README.md) |
| 架构设计文档 | 架构、路由预算与框架问答 | [docs/architecture/](docs/architecture/) |
| 工作流说明 | CI 工作流配置说明（另见 [ci.yml](.github/workflows/ci.yml)） | [.github/workflows/README.md](.github/workflows/README.md) |

评测脚本入口（需配置好模型服务后按需运行）：`python evals/run_eval.py`（离线）、`python evals/run_live_eval.py`（在线）。

## 测试与 CI

CI（`.github/workflows/ci.yml`）在 Python 3.11 / 3.12 矩阵上执行：

1. `uv sync --frozen --extra dev`
2. `ruff check .`
3. `coverage run -m pytest` + 覆盖率门槛 `--fail-under=75`

远端 GitHub Actions CI 实测（提交 `975b7a8`，run [51913297699](https://github.com/zhu-weiyuan/simple-agent/actions/runs/51913297699)）：

- Python 3.11 / 3.12 双矩阵均 `success`：后端 pytest **766 passed, 1 skipped**，总覆盖率 **83%**（高于 75% 门禁线），`ruff check .` 0 告警
- 前端 Node 原生测试（本地）：**14 / 14 通过**

本地复跑：

```bash
ruff check .
pytest
node --test tests/frontend/audio.test.mjs tests/frontend/session-queue.test.mjs tests/frontend/sse-markdown.test.mjs
```

## 目录结构

```text
simple-agent/
├── app_prod.py                 # FastAPI 主入口、路由、SSE 与认证装配
├── src/my_agent/
│   ├── core/                   # 对话、上下文与执行核心
│   ├── llm/                    # 模型客户端、网关与错误处理
│   ├── tools/                  # 工具注册、校验与内置工具
│   ├── memory/                 # 长期记忆与检索
│   ├── security/               # 输入检查与权限控制
│   ├── graph/                  # 任务编排与状态图
│   ├── dsh_state_machine.py    # DSH 持久化状态机
│   ├── asr.py                  # 服务端语音识别（PCM16 -> WAV -> ASR）
│   ├── jobs.py                 # 后台任务管理（psutil 进程存活探测）
│   ├── idempotency.py          # 幂等存储与 TTL
│   └── multiagent.py / a2a.py  # 多 Agent 协作与 A2A 接口
├── web/                        # index.html / dashboard.html / a2a.html
├── tests/                      # 单元测试、集成测试、frontend/*.test.mjs
├── scripts/                    # 诊断与运维脚本
├── evals/                      # 评测脚本与数据
└── pyproject.toml / uv.lock    # 项目元数据与锁定依赖
```

## 已知限制（如实说明）

- `API_KEYS` 未设置时鉴权为放开状态，只适合本地开发；不要在公网裸跑空 `API_KEYS`。
- 当前 `dsh_state_machine.py` 中 `run_tests` 在工具返回后仍可能提前标记 `concluded` 并输出兜底文案（如“任务已完成，但未生成回复”）。修复方案已在外部原型对照实验中验证有效，但**尚未合入本仓库代码**。
- 客户端断开后当前连接上的流式处理会中止；断线重连自动补发尚未作为主链默认能力合入。
- 语音输入依赖外部 SiliconFlow ASR 可用性与额度；服务不可达时会明确报错而不会假装转写成功。

## Roadmap（原型已验证，尚未合入主仓）

以下项目已在独立实验目录做过真实对照测试，属于后续迭代候选，**不代表当前版本已具备**：

- **测试收尾防提前结束（A1）**：移除测试工具返回后的提前收尾判定。原型 10 题两臂 pytest 通过率均为 100%，OFF 臂 10/10 返回兜底空回复、ON 臂最终回答正确率 100%（McNemar p=0.00195）。
- **版本化上下文微折叠（A4）**：替代粗暴尾部截断。原型在保持 100% 准确率同时节省 28.8% prompt tokens（对照朴素截断准确率掉到 0% / 75% / 0%）。
- **用户手改文件的乐观锁保护（B2）**：文件写入前校验外部修改并保留用户改动，原型用户改动保留率 0% → 100%。
- **LLM 调用录制回放与断线补发（B3 / A6）**：回放测试提速约 27 倍且工具序列 100% 一致；断线重连补发在原型中做到零丢失、零重复。
- **并行工具调用的适用边界**：实验表明 I/O 工具并行需配合线程卸载（`asyncio.to_thread` 原型把 150ms I/O 的并发耗时从 606ms 降到 155ms）；而“写工具结果硬门控”（B1）与“每次工具调用内联 ruff”（B4）原型实测分别出现准确率零提升但 prompt tokens +36.2%、以及 0/8 捕获且 tokens +24.4%，因此不作为默认强开方向。

## 开发与贡献

1. Fork → Clone → `pip install -e ".[dev]"`（或 `uv sync --frozen --extra dev`）。
2. 可选启用本地 pre-commit：`.pre-commit-config.yaml` 已配置 `ruff`、`ruff-format` 及 trailing-whitespace / check-yaml / check-added-large-files 等基础检查钩子（未配置 mypy 钩子）。
3. 提交前确保 `ruff check .` 与 `pytest` 全绿；PR 按仓库模板说明动机、测试与回滚方式，等待 CI 矩阵（3.11 / 3.12）绿灯。

## 致谢（设计参考）

- [strands-agents](https://github.com/strands-agents) — Agent 运行时与工具抽象思路参考
- [A2A Protocol](https://github.com/google/A2A) — Agent 间互操作协议参考
- [LangGraph](https://github.com/langchain-ai/langgraph) — 状态图与检查点编排思路参考
- [AgentScope](https://github.com/modelscope/agentscope) — 多 Agent 运行时模式参考

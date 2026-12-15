# SimpleAgent 变更总结

## 📋 概览

本次变更解决了三个核心问题：
1. **多轮工具调用触发 "No user query found in messages"**
2. **会话压缩丢失 user 消息导致历史不显示**
3. **配置调优：上下文窗口 128K + 80% 预算**

---

## 🔧 核心修复

### 1. 多轮工具调用的 "No user query found" 修复

**问题**：工具执行后 session 以 `tool` role 结尾，下一轮 LLM 调用时 chat template 校验失败。

**修复文件**：`src/my_agent/core/engine.py` - `_assemble_messages()`

```python
# Fix for "No user query found in messages" during multi-tool-call iterations:
# After a tool result, the next LLM call needs a user message at the end.
# Many chat templates (llama.cpp, vLLM) require conversation to end with user.
if openai_msgs and openai_msgs[-1].get("role") == "tool":
    continue_prompt = Message.user("基于上述工具结果，请给出最终回答。")
    openai_msgs.append(continue_prompt.to_openai())
    logger.debug("Added continue directive after tool result for chat template")
```

**关键点**：仅注入给 LLM 的消息列表，**不持久化**到 session。

---

### 2. 会话压缩保护 user 消息

**问题**：`SessionState.compact()` 按"最近 N 条非系统消息"保留，旧的 user 消息被摘要化丢弃。

**修复文件**：`src/my_agent/types/session.py` - `compact()`

```python
# CRITICAL FIX: Never drop user messages - they are the conversation anchor
user_msgs = [m for m in non_system if m.role.value == "user"]
other_msgs = [m for m in non_system if m.role.value != "user"]

# Keep recent other messages (assistant + tool) within budget
keep_other = other_msgs[-keep_count:] if len(other_msgs) > keep_count else other_msgs
older_other = other_msgs[:-keep_count] if len(other_msgs) > keep_count else []

# ALL user messages are kept (they're the conversation anchor)
to_summarize = older_other  # 只压缩旧的 assistant/tool 消息
```

**保证**：所有 user 消息永不丢弃，仅压缩旧的 assistant/tool 消息。

---

### 3. 预算裁剪必留 user 消息组

**问题**：`fit_messages_to_budget` 预算紧张时可能丢弃包含 user 消息的组。

**修复文件**：`src/my_agent/core/context_assembler.py` - `fit_messages_to_budget()`

```python
# 找到包含最近 user 消息的组索引
user_group_idx = -1
for idx in range(len(groups) - 1, -1, -1):
    if any(m.role.value == "user" for m in groups[idx]):
        user_group_idx = idx
        break

# 必留条件：最后一组(gi=0) 或 包含最近用户消息的组
must_keep = (gi == 0) or (orig_idx == user_group_idx)
if must_keep or used + g_tokens <= budget:
    kept_rev.append(group)
```

---

### 4. API 优雅处理损坏会话

**修复文件**：`app_prod.py` - `get_session_messages()`

```python
# 检测是否有 user 消息
has_user_msg = any(m.get("role") == "user" for m in messages)
original_msg_count = (info or {}).get("message_count", 0)

if not has_user_msg and original_msg_count > 0 and messages:
    messages.insert(0, {"role": "system", "content": 
        "⚠️ 会话历史不完整：数据库记录 N 条消息，但用户提问已丢失（可能因早期压缩策略导致）"})
elif not has_user_msg and original_msg_count > 0 and not messages:
    messages.append({"role": "system", "content": 
        "⚠️ 会话记录丢失：数据库记录 N 条消息，但快照为空（可能因服务重启未及时持久化）"})
```

---

### 5. 定期持久化防止数据丢失

**新增文件**：`app_prod.py` - `_periodic_persistence_loop()`

```python
async def _periodic_persistence_loop(stop: asyncio.Event, interval: int = 60) -> None:
    """每 60 秒持久化所有活跃会话，防止服务重启丢失未落盘数据。"""
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass
        if stop.is_set(): break
        try:
            persisted = await asyncio.to_thread(session_manager.persist_all)
            if persisted:
                logger.debug("periodic persistence: persisted %d sessions", persisted)
        except Exception as e:
            logger.warning("periodic persistence failed: %s", e)
```

在 `lifespan` 中启动：
```python
persist_stop = asyncio.Event()
persist_task = asyncio.create_task(_periodic_persistence_loop(persist_stop, interval=60))
```

---

## ⚙️ 配置变更

| 参数 | 旧值 | 新值 | 文件 |
|------|------|------|------|
| `CONTEXT_WINDOW` | 32768 | **131072** (128K) | `app_prod.py`, `engine.py` |
| `target_ratio` | 0.6 | **0.8** (80%) | `engine.py`, `context_assembler.py` |
| 有效预算 | ~19.6K | **~104K** tokens | — |
| `max_tool_calls` | 10 | **20** | `engine.py` (4处默认值) |
| `LLM_IDLE_TIMEOUT` | 120s | **300s** | `app_prod.py` |
| 前端总超时 | 180s | **300s** | `web/index.html` |
| 前端空闲超时 | 45s | **60s** | `web/index.html` |

---

## 🧹 清理

- 移除前端调试 `console.log`：`openSession`、`addMsg`、`clearChatArea`
- 删除测试脚本：`test_*.py`、`verify_*.py`、`find_*.py`

---

## ✅ 验证结果

### 多轮工具调用
```
Turn 1: "列出当前目录" ✅
Turn 2: "列出src目录" (同session) ✅  
Turn 3: "列出src/my_agent目录" (同session) ✅
```

### 会话历史加载
```
Session sess-0e1842b0db09427f8e25049f: 9 条消息完整显示
- 3 个 user 消息 ✅
- 6 个 assistant 消息 ✅
```

### 损坏会话友好提示
- `sess-4686e...` (0 snapshots) → "⚠️ 会话记录丢失：数据库记录 12 条消息，但快照为空"
- `sess-06b20...` (无 user) → "⚠️ 会话历史不完整：数据库记录 9 条消息，但用户提问已丢失"

---

## 📁 修改文件清单

| 文件 | 变更类型 |
|------|----------|
| `src/my_agent/core/engine.py` | 核心修复 + 配置 |
| `src/my_agent/types/session.py` | compact 保护 user |
| `src/my_agent/core/context_assembler.py` | 预算裁剪必留 user 组 |
| `app_prod.py` | API 友好提示 + 定期持久化 + 配置 |
| `src/my_agent/core/context_assembler.py` | target_ratio 0.8 |
| `web/index.html` | 清理 console.log + 超时配置 |

---

## 🚀 部署建议

```bash
# 环境变量可选覆盖
export CONTEXT_WINDOW=131072
export LLM_IDLE_TIMEOUT_SECONDS=300
export MAX_TOOL_CALLS=20
```

服务已在后台运行：`http://localhost:8000/`
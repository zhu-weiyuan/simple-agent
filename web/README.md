# SimpleAgent Web 前端

本目录为 `app_prod.py` 直接托管的原生 ES Module 前端（无需构建工具、无外部 CDN 依赖）。生产服务启动后：

- 对话控制台：`http://localhost:8000/`（或 `/index.html`）
- 运行监控面板：`http://localhost:8000/dashboard`
- A2A 协作管理：`http://localhost:8000/a2a`（`/a2a.html` 同样可访问）
- 静态资源：`/assets/css/*` 与 `/assets/js/*` 由 `StaticFiles` 直接返回，**不需要登录鉴权**；接口调用由 `api.js` 统一注入 `X-User-Id` 与 `Authorization: Bearer <token>`，401 自动回到登录页。

## 目录结构

```
web/
  index.html                 # 对话页语义壳（零内联 onclick）
  dashboard.html             # 运行监控页
  a2a.html                   # A2A 管理页
  assets/
    css/
      tokens.css             # 三页共享 design tokens、顶栏、按钮、徽章、表单、深浅主题
      chat.css               # 对话布局、气泡、工具轨迹抽屉、待发送队列栏、右侧检查器
      pages.css              # 监控与 A2A 页面的 KPI 卡片、面板、表格、SVG 折线
    js/
      package.json           # 声明 type=module，方便 Node 直接测试
      lib/
        dom.js               # 安全 DOM 构造（不用 innerHTML 拼接不可信字符串）、SVG 图标、下载
        api.js               # 带身份头的 fetch 封装、401 回调、JSON 辅助方法
        sse.js               # 纯函数增量 SSE 解析器（CRLF、多行 data、注释心跳、[DONE]）
        markdown.js          # 先转义 + 代码槽位保护的安全 Markdown 渲染（表格/列表/引用/代码）
        session-queue.js     # 按会话隔离的运行与待发送队列状态机（纯 JS，无 DOM）
        page-common.js       # 主题切换持久化、成本/任务格式化与 A2A 计数兼容
      chat/
        i18n.js              # 中英文案
        message-view.js      # 消息气泡、多轮 final 分段渲染、思考/工具轨迹抽屉
        inspector.js         # 右侧检查器：后台任务（取消/输出）、长期记忆、成本预算、会话事件
        chat-controller.js   # 登录、会话列表、SSE 生命周期、steer、取消、语音（后端 ASR）、导出与队列泵
      dashboard-page.js      # 并行拉取 + 防重入锁 + 页面隐藏暂停的监控控制器
      a2a-page.js            # 幂等 task_id 提交、跨 Agent 任务合并、取消、状态筛选
tests/frontend/
  session-queue.test.mjs     # Node 内置测试：队列隔离、draft sid 迁移、手动中止与超时区分等
  sse-markdown.test.mjs      # Node 内置测试：SSE 拆包粘包与 Markdown 安全/XSS
```

## 交互语义与已修复的关键 bug

1. **处理中按钮切换为「中止」**：点击中止先调用 `POST /api/cancel` 通知后端停止 DSH loop，再本地 `AbortController.abort()`；`stopReason` 记录在运行对象上，catch 读取该值判定为用户中止——**保留已生成的部分输出并显示“已中止生成”**，不再误判为超时删掉气泡。
2. **待发送队列按会话严格隔离**：
   - 队列挂在会话视图的持久 record 上（`viewKey` 不变），后端返回真实 `session_id` 只写入 `record.sessionId`，**新会话首轮拿到真实 sid 后排队消息不会丢失 key 归属**。
   - 界面只渲染当前会话的待发送项；插话只能操作当前会话队列里的条目，气泡只画进该会话自己的 DOM 容器。切到别的会话后，后台会话继续更新自己的容器。
   - 默认本轮结束后按 FIFO 逐条自动发出；`↑ 立即` 调用 `/api/steer` `next_step` 立即插话，`下一轮` 调用 `next_turn` 在当前引擎循环内接棒。
   - **用户手动中止会暂停该会话队列自动连发**（`queuePaused=true`），队列栏显示「继续发送队列」与「清空队列」供用户显式控制。
   - 每个请求携带 `Idempotency-Key` 请求头（值为消息 UUID），配合后端幂等租约避免重试造成重复工具副作用。
3. **IME 兼容与输入安全**：中文输入法选词 Enter（`e.isComposing` / `keyCode === 229`）不会误触发发送；语音识别结果填入输入框由用户确认后发送，不在识别结束时擅自发半句话。
   - **语音输入走服务端 ASR（不再使用 Chrome Web Speech API）**：浏览器内置 `SpeechRecognition` 依赖 Google 服务，国内网络不可达时会报 `network` 错误。现改为 `getUserMedia` + Web Audio（`ScriptProcessor`）本地采集音频并线性重采样为 16kHz 单声道 PCM16，点击红色停止按钮后上传到后端 `POST /api/voice/transcribe`，由 `src/my_agent/asr.py` 调用 SiliconFlow `FunAudioLLM/SenseVoiceSmall` 识别。前端保持“红钮白方块录音态（带声纹条）→ 处理中 → 填入输入框 / 错误提示”状态机，不做不存在的伪实时逐字上屏。密钥读取顺序：`SILICONFLOW_API_KEY` → `EMBEDDING_API_KEY`（环境变量优先，缺省回退读取项目根 `.env`）。纯函数重采样/拼接/合并逻辑在 `assets/js/lib/audio.js`（`node --test tests/frontend/audio.test.mjs` 覆盖），后端测试在 `tests/test_voice_asr.py`。
4. **轨迹与正文分离**：`progress` / 工具参数只进入可折叠的 `run-trace` 抽屉；`final` / `token` 才进入正式回答 Markdown；同一 SSE 因 NEXT_TURN 插话产生的第二个 `final` 渲染为新的回答分段而不是覆盖或混排。

## 运行单元测试

无需安装 npm 依赖（Node 22+ 内置 `node --test`）：

```powershell
node --test tests/frontend/session-queue.test.mjs tests/frontend/sse-markdown.test.mjs
```

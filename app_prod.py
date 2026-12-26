#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SimpleAgent v2.1 — Production Web Server (FastAPI) — P6 canonical entrypoint

规范入口是本文件 ``app_prod.py``(文件名不含点,可作为 uvicorn import string:
``uvicorn app_prod:app``)。``app.prod.py`` 保留为兼容 shim。

P6 变化摘要:
- 会话隔离: SessionManager (LRU 500 + SQLite 持久化), session_id 全链路
- /api/chat 全 async: 非流式 arun + 请求级超时; 流式 SSE 走 arun_stream 真流式,
  断连即取消
- 探针拆分: /healthz(纯存活) /api/ready(sqlite 可写+配置) /api/health(详情,
  LLM 连通 httpx async 3s 非致命)
- /api/metrics: PlainTextResponse + 合法 Prometheus 文本; http 请求中间件计量
- CorrelationID: contextvar + 响应头替换 + 日志携带 request_id
- 优雅停机: 无自定义 signal handler; lifespan shutdown drain 在途请求(<=30s)
  + 会话落盘
- AlertService 后台 asyncio task 每 30s 检查,不在请求内联
- 全局 SqliteConversationStore 单例; facts.json 读取合并为函数

启动:
    uvicorn app_prod:app --host 0.0.0.0 --port 8000
    或: WORKERS=2 python app_prod.py
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import sqlite3
import os
import sys
import time
import threading
import functools
import inspect
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse
from contextlib import asynccontextmanager

# ── 进程启动时间 (uptime 基准) ───────────────────────────────
_PROCESS_START = time.time()

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

# ── 三方依赖 (fastapi 为硬依赖; 其余守卫) ─────────────────────
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.staticfiles import StaticFiles
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field
from jsonschema import Draft202012Validator, ValidationError
from jsonschema.exceptions import SchemaError

try:
    import psutil  # type: ignore
except ImportError:
    psutil = None

try:
    import httpx  # type: ignore
except ImportError:
    httpx = None

# ── 内部模块 ─────────────────────────────────────────────────
from my_agent.core.engine import QueryEngine, QueryContext, compose_system_prompt
from my_agent.compaction import CompactionEngine, CompactionConfig
from my_agent.core.hooks import HookPoint, HookRegistry
from my_agent import auth as auth_mod
from my_agent.auth import UserStore, AuthError
from my_agent.user_memory import UserMemoryStore
from my_agent.tools.registry import ToolRegistry
from my_agent.llm import LLMClient, AsyncLLMClient
from my_agent.memory.sqlite_store import SqliteConversationStore
from my_agent.session_manager import SessionManager, new_session_id
from my_agent.types.session import SessionState
from my_agent.cost_tracker import CostTracker
from my_agent.tool_call_log import ToolCallRecorder
from my_agent.gateway import (
    BudgetExceededError, BudgetPolicy, ModelGateway, ModelRoute)
from my_agent.router import RouteRule, RoutingPriority, RuleBasedRouter
from my_agent.observability import get_metrics as get_obs_metrics, get_alerts
from my_agent.metrics import record_request as record_http_request
from my_agent.idempotency import IdempotencyStore, create_idempotency_store
from my_agent.artifact_store import ArtifactStore
from my_agent.session_events import SessionEventLog
from my_agent.jobs import JobManager
from my_agent.a2a_hub import A2AHub, build_hub_from_env, register_a2a_routes
from my_agent.security import redact as pii_redact, scan_and_log as pii_scan
from my_agent.security import scan_input as prompt_scan

# 可选模块 (上传包中可能缺失) — 守卫导入
try:
    from my_agent.sentiment import analyze as sentiment_analyze  # type: ignore
except ImportError:
    sentiment_analyze = None
try:
    from my_agent.summary import summarize as conversation_summary  # type: ignore
except ImportError:
    conversation_summary = None

# ── Correlation ID: contextvar + 日志注入 ────────────────────
_request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "request_id", default="-")


class _RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = _request_id_var.get()
        return True


logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format='{"ts": "%(asctime)s", "level": "%(levelname)s", '
           '"logger": "%(name)s", "request_id": "%(request_id)s", '
           '"message": "%(message)s"}',
)
for _h in logging.getLogger().handlers:
    _h.addFilter(_RequestIdFilter())
logger = logging.getLogger("app")

# DSH-style system prompt for SimpleAgent
_SYSTEM_PROMPT_DSH = (
    "You are SimpleAgent v2.1, an execution-oriented AI agent.\n\n"
    "Workspace: /mnt/c/Users/Administrator/.openclaw/workspace1/simple-agent.\n"
    "First understand the user's goal, then use the fewest sufficient tool calls. Answer directly when tools are unnecessary.\n\n"
    "Tool rules: never invent file contents. For a known exact path use read_file, file_info, or read_json. "
    "For an unknown path use list_files or search_files first. Use search_text for content keywords and read_file_range for a small slice of a large file. "
    "After a tool failure, explain the reason and correct the path or arguments before retrying at most once; do not retry deterministic errors.\n\n"
    "Exploration rules: for requests such as full, comprehensive, or inspect the project, list the root and relevant subdirectories first, "
    "then read the README, entrypoints, and source files most relevant to the request. Explore by task value, not by an artificial requirement to read every directory or file. "
    "Every tool call must advance the goal. When evidence is sufficient, summarize immediately. Long tasks may continue in phases, but progress notes such as 'I will keep exploring' are never a final answer.\n\n"
    "Output rules: planning, progress, and intermediate judgments are internal. Only the completion summary is a final answer. "
    "Write final answers in Chinese, distinguish confirmed facts from inferences and unchecked areas, and never claim to have read a file that was not read.\n\n"
    "System directive: for a message beginning with '[system directive]', immediately call the specified tool without acknowledgement or explanation; continue only after the result returns."
)

SYSTEM_PROMPT = os.environ.get("SYSTEM_PROMPT", _SYSTEM_PROMPT_DSH)


REQUEST_TIMEOUT_SECONDS = float(os.environ.get("REQUEST_TIMEOUT_SECONDS", "3600"))
LLM_IDLE_TIMEOUT_SECONDS = float(os.environ.get("LLM_IDLE_TIMEOUT_SECONDS", "3600"))
# Persisting the completed session must not keep the user's SSE connection open.
# The persistence task is deliberately bounded and runs after the terminal frame.
STREAM_PERSIST_TIMEOUT_SECONDS = max(0.5, float(os.environ.get("STREAM_PERSIST_TIMEOUT_SECONDS", "30")))
IDEMPOTENCY_FINALIZE_TIMEOUT_SECONDS = max(0.5, float(os.environ.get("IDEMPOTENCY_FINALIZE_TIMEOUT_SECONDS", "30")))
SHUTDOWN_DRAIN_SECONDS = float(os.environ.get("SHUTDOWN_TIMEOUT_SECONDS", "300"))
DB_PATH = os.environ.get("CONVERSATIONS_DB", "conversations.db")
MAX_SESSIONS = int(os.environ.get("MAX_SESSIONS", "500"))
HEALTH_CHECK_LLM_TIMEOUT = float(os.environ.get("HEALTH_CHECK_LLM_TIMEOUT", "3"))
HEALTH_CACHE_TTL_SECONDS = max(1.0, float(os.environ.get("HEALTH_CACHE_TTL_SECONDS", "15")))
HEALTH_REFRESH_INTERVAL_SECONDS = max(1.0, float(os.environ.get("HEALTH_REFRESH_INTERVAL_SECONDS", "15")))
STRUCTURED_OUTPUT_MAX_ATTEMPTS = max(1, int(os.environ.get("STRUCTURED_OUTPUT_MAX_ATTEMPTS", "2")))
REQUIRE_LLM_FOR_READINESS = os.environ.get("REQUIRE_LLM_FOR_READINESS", "true").strip().lower() not in ("0", "false", "no")
# /api/health is polled frequently by dashboards and load balancers.  Keep
# dependency probes out of the request path; /api/ready remains the strict,
# synchronous readiness contract.
IDEMPOTENCY_KEY_MAX_LENGTH = 255
ARTIFACT_STORE_DIR = os.environ.get("ARTIFACT_STORE_DIR", "runtime/artifacts")
ARTIFACT_MAX_INLINE_BYTES = int(os.environ.get("ARTIFACT_MAX_INLINE_BYTES", "12000"))
ARTIFACT_MAX_BYTES = int(os.environ.get("ARTIFACT_MAX_BYTES", "5000000"))
SESSION_EVENT_DIR = os.environ.get("SESSION_EVENT_DIR", "runtime/session-events")
JOB_STORE_DIR = os.environ.get("JOB_STORE_DIR", "runtime/jobs")
# Runtime data is intentionally bounded: large tool outputs and background-job
# logs must not gradually exhaust the service volume during long-running use.
# Set a value to 0 to disable one specific policy when external retention owns it.
RUNTIME_RETENTION_INTERVAL_SECONDS = max(60.0, float(os.environ.get("RUNTIME_RETENTION_INTERVAL_SECONDS", "900")))
ARTIFACT_RETENTION_TTL_SECONDS = max(0.0, float(os.environ.get("ARTIFACT_RETENTION_TTL_SECONDS", "604800")))
ARTIFACT_RETENTION_MAX_BYTES = max(0, int(os.environ.get("ARTIFACT_RETENTION_MAX_BYTES", "262144000")))
SESSION_EVENT_RETENTION_TTL_SECONDS = max(0.0, float(os.environ.get("SESSION_EVENT_RETENTION_TTL_SECONDS", "1209600")))
SESSION_EVENT_RETENTION_MAX_BYTES = max(0, int(os.environ.get("SESSION_EVENT_RETENTION_MAX_BYTES", "104857600")))
JOB_RETENTION_TTL_SECONDS = max(0.0, float(os.environ.get("JOB_RETENTION_TTL_SECONDS", "1209600")))
JOB_RETENTION_MAX_OUTPUT_BYTES = max(0, int(os.environ.get("JOB_RETENTION_MAX_OUTPUT_BYTES", "209715200")))


# ── API Key Auth Decorator (P0 修复版保留) ────────────────────
def _is_production_env() -> bool:
    """与 auth.py 生产判定对齐：ENVIRONMENT/APP_ENV 为 prod/production。"""
    env = os.environ.get("ENVIRONMENT", os.environ.get("APP_ENV", "")).strip().lower()
    return env in {"prod", "production"}


def auth_required(func):
    """Minimal API-key auth: X-API-Key vs API_KEYS env (comma separated).
    DEV_AUTH_BYPASS 旁路仅在非生产环境生效；生产环境强制走 API_KEYS 校验。
    注意：API_KEYS 为空时不校验直接放行（沿用 dev 行为），这是风险点，
    生产部署必须显式配置 API_KEYS，不能依赖空值放行。"""
    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        # 开发模式跳过认证(与旧版 .env 的 DEV_AUTH_BYPASS=1 约定保持兼容)；
        # 生产环境即使开启旁路也不再放行，必须校验 API_KEYS。
        bypass = os.environ.get("DEV_AUTH_BYPASS", "").strip() in ("1", "true", "yes")
        if bypass and not _is_production_env():
            return await func(*args, **kwargs)
        api_keys = [k.strip() for k in os.environ.get("API_KEYS", "").split(",")
                    if k.strip()]
        if api_keys:
            request = kwargs.get("request")
            if request is None:
                request = next(
                    (a for a in list(args) + list(kwargs.values())
                     if isinstance(a, Request)), None)
            provided = request.headers.get("X-API-Key") if request is not None else None
            if provided in api_keys:
                return await func(*args, **kwargs)
            # 网页端登录拿到的是 Bearer JWT，不会额外保存 X-API-Key；
            # 有效 JWT 应与 X-API-Key 等价放行，否则 /api/chat 会误报 401。
            auth_header = request.headers.get("Authorization", "") if request is not None else ""
            if auth_header.lower().startswith("bearer "):
                try:
                    claims = auth_mod.decode_token(auth_header[7:].strip())
                    if claims.get("sub"):
                        return await func(*args, **kwargs)
                except Exception:  # noqa: BLE001
                    pass
            raise HTTPException(status_code=401, detail="Invalid or missing API key")
        # API_KEYS 为空时此处直接放行（dev 兜底），生产请勿保持空值。
        return await func(*args, **kwargs)
    return wrapper


# ── Configuration Validation ─────────────────────────────────
class ConfigValidator:
    REQUIRED_VARS = ["OPENAI_API_KEY", "OPENAI_BASE_URL"]
    SECURITY_VARS = ["JWT_SECRET"]

    @classmethod
    def validate(cls) -> bool:
        errors = []
        for var in cls.REQUIRED_VARS:
            if not os.environ.get(var):
                errors.append(f"Missing required environment variable: {var}")
        if os.environ.get("ENVIRONMENT") == "production":
            for var in cls.SECURITY_VARS:
                secret = os.environ.get(var)
                if not secret:
                    errors.append(f"Missing security variable in production: {var}")
                elif len(secret) < 32:
                    errors.append(f"{var} must be at least 32 characters in production")
        base_url = os.environ.get("OPENAI_BASE_URL", "")
        if base_url and not base_url.startswith(("http://", "https://")):
            errors.append(f"Invalid OPENAI_BASE_URL format: {base_url}")
        for error in errors:
            logger.error("[CONFIG ERROR] %s", error)
        return not errors


# ── Correlation ID Middleware (替换 header 而非 append) ───────
class CorrelationIDMiddleware:
    def __init__(self, app):
        self.app = app
        self.header_name = os.environ.get("CORRELATION_ID_HEADER", "X-Request-ID")

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        header_key = self.header_name.lower().encode()
        headers = dict(scope.get("headers", []))
        correlation_id = headers.get(
            header_key,
            f"req-{int(time.time() * 1000)}-{os.urandom(4).hex()}".encode()
        ).decode()
        token = _request_id_var.set(correlation_id)

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                out = [(k, v) for (k, v) in message.get("headers", [])
                       if k.lower() != header_key]
                out.append((header_key, correlation_id.encode()))
                message["headers"] = out
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            _request_id_var.reset(token)


# ── Rate Limiter (内存版: 加锁 + 定期清理) ────────────────────
class RateLimiter:
    """Sliding-window in-memory rate limiter per IP (thread/async safe)."""

    def __init__(self, max_requests: int = 30, window_seconds: int = 60):
        self.max_requests = max_requests
        self.window = window_seconds
        self._requests: Dict[str, List[float]] = defaultdict(list)
        self._lock = threading.Lock()
        self._last_cleanup = time.time()

    def is_allowed(self, key: str) -> bool:
        now = time.time()
        cutoff = now - self.window
        with self._lock:
            if now - self._last_cleanup > self.window:
                self._cleanup(cutoff)
                self._last_cleanup = now
            bucket = [t for t in self._requests[key] if t > cutoff]
            if len(bucket) >= self.max_requests:
                self._requests[key] = bucket
                return False
            bucket.append(now)
            self._requests[key] = bucket
            return True

    def _cleanup(self, cutoff: float) -> None:
        stale = [k for k, ts in self._requests.items()
                 if not ts or ts[-1] <= cutoff]
        for k in stale:
            del self._requests[k]

    def get_remaining(self, key: str) -> int:
        cutoff = time.time() - self.window
        with self._lock:
            current = [t for t in self._requests.get(key, []) if t > cutoff]
        return max(0, self.max_requests - len(current))


_rate_limiter = RateLimiter(
    max_requests=int(os.environ.get("RATE_LIMIT_REQUESTS", "300")),
    window_seconds=int(os.environ.get("RATE_LIMIT_WINDOW", "60")),
)

# ── 在途请求计数 (graceful drain 用, middleware 维护) ─────────
class InflightCounter:
    def __init__(self):
        self._count = 0
        self._lock = threading.Lock()

    def inc(self):
        with self._lock:
            self._count += 1

    def dec(self):
        with self._lock:
            self._count = max(0, self._count - 1)

    @property
    def count(self) -> int:
        with self._lock:
            return self._count


_inflight = InflightCounter()
_request_counter = {"total": 0, "errors": 0}

# ── 全局单例: store / session manager / engine / cost ────────
obs_metrics = get_obs_metrics()
alert_service = get_alerts()
alert_service.add_rule("high_latency", "request_latency", threshold=5000)

_sqlite_store = SqliteConversationStore(DB_PATH)
idempotency_store = create_idempotency_store(
    DB_PATH,
    pending_ttl_seconds=float(os.environ.get("IDEMPOTENCY_PENDING_TTL", "300")),
    completed_ttl_seconds=float(os.environ.get("IDEMPOTENCY_COMPLETED_TTL", "86400")),
    backend=os.environ.get("IDEMPOTENCY_BACKEND") or "redis",
    redis_url=(os.environ.get("REDIS_URL") or "redis://127.0.0.1:6379/0"),
)
# SessionManager 的系统提示词也经保密加固组装 (恢复/新建会话时领头 system 消息
# 即带保密指令), 与 engine 组装保持一致。
session_manager = SessionManager(
    system_prompt=compose_system_prompt(SYSTEM_PROMPT),
    store=_sqlite_store, max_sessions=MAX_SESSIONS)
cost_tracker = CostTracker(db_path=DB_PATH)
# SA-01: 工具调用审计记录器（内存缓冲，关停 flush 到 tool_calls 表）
tool_call_recorder = ToolCallRecorder(db_path=DB_PATH)

# ── 用户身份 + 用户级长期记忆 单例 ───────────────────────────
user_store = UserStore(DB_PATH)


def _env_float(name: str, default: float) -> float:
    """Read a positive float setting without making startup fragile."""
    try:
        value = float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _env_int(name: str, default: int) -> int:
    """Read a positive integer setting without making startup fragile."""
    try:
        value = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


# User-memory retrieval is an optional enhancement.  It may use remote
# embedding/reranking services, so it must never delay the first chat frame
# for tens of seconds when a provider is slow or unavailable.
MEMORY_RECALL_TIMEOUT_SECONDS = _env_float("MEMORY_RECALL_TIMEOUT_SECONDS", 2.5)


def _make_embed_fn():
    """Create the independent remote embedding client for user-memory retrieval.

    ``EMBEDDING_*`` deliberately does not share the chat LLM configuration. The
    legacy ``MY_AGENT_*`` fallback remains only for existing deployments that have
    not migrated. ``UserMemoryStore`` owns the safe local hash fallback when this
    request fails.
    """
    base_url = os.environ.get("EMBEDDING_BASE_URL") or os.environ.get("MY_AGENT_BASE_URL")
    api_key = os.environ.get("EMBEDDING_API_KEY") or os.environ.get("MY_AGENT_API_KEY")
    model = os.environ.get("EMBEDDING_MODEL") or os.environ.get("MY_AGENT_MODEL")
    if not (base_url and api_key and model and httpx is not None):
        return None

    timeout = _env_float("EMBEDDING_TIMEOUT_SECONDS", 30.0)
    dimensions = _env_int("EMBEDDING_DIMENSIONS", 0)
    allow_truncation = os.environ.get("EMBEDDING_ALLOW_TRUNCATION", "1").strip().lower() in {
        "1", "true", "yes", "on"
    }

    def _embed(text: str):
        payload: Dict[str, Any] = {
            "model": model,
            "input": text,
            "encoding_format": "float",
        }
        if dimensions:
            payload["dimensions"] = dimensions
        # The provider honors ``dimensions`` directly. ``allow_truncation``
        # controls our response validation below rather than adding a
        # provider-specific field that compatible gateways may reject.
        resp = httpx.post(
            f"{base_url.rstrip('/')}/embeddings",
            headers={"Authorization": f"Bearer {api_key}"},
            json=payload,
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json().get("data") or []
        if not data or not isinstance(data[0].get("embedding"), list):
            raise ValueError("embedding response does not contain a vector")
        vector = data[0]["embedding"]
        if dimensions and len(vector) != dimensions:
            if len(vector) > dimensions and allow_truncation:
                vector = vector[:dimensions]
            else:
                raise ValueError(
                    f"embedding dimension mismatch: expected {dimensions}, got {len(vector)}"
                )
        return vector

    return _embed


def _make_rerank_fn():
    """Create the independent remote reranker used after local memory retrieval.

    Any transport/provider failure is caught by ``UserMemoryStore`` and leaves
    the locally ranked candidates available; a remote reranker must never make a
    chat request fail.
    """
    if os.environ.get("RAG_RERANKER", "remote").strip().lower() in {
        "0", "false", "off", "none", "disabled"
    }:
        return None
    base_url = os.environ.get("RERANKER_BASE_URL")
    api_key = os.environ.get("RERANKER_API_KEY")
    model = os.environ.get("RERANKER_MODEL")
    if not (base_url and api_key and model and httpx is not None):
        return None

    timeout = _env_float("RERANKER_TIMEOUT_SECONDS", 60.0)

    def _rerank(query: str, documents: List[str]):
        if not documents:
            return []
        resp = httpx.post(
            f"{base_url.rstrip('/')}/rerank",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "model": model,
                "query": query,
                "documents": documents,
                "top_n": len(documents),
                "return_documents": False,
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        scores: List[Optional[float]] = [None] * len(documents)
        for item in resp.json().get("results") or []:
            index = item.get("index")
            score = item.get("relevance_score")
            if isinstance(index, int) and 0 <= index < len(scores) and isinstance(score, (int, float)):
                scores[index] = float(score)
        if any(score is None for score in scores):
            raise ValueError("rerank response is missing one or more document scores")
        return [float(score) for score in scores if score is not None]

    return _rerank


user_memory = UserMemoryStore(
    DB_PATH,
    embed_fn=_make_embed_fn(),
    rerank_fn=_make_rerank_fn(),
    rerank_min_score=float(os.environ.get("RAG_MIN_RERANK_SCORE", "0.05")),
    rerank_candidate_limit=_env_int("RERANKER_MAX_CANDIDATES", 20),
)

sync_llm = LLMClient()
try:
    async_llm: Optional[AsyncLLMClient] = AsyncLLMClient()
except RuntimeError:  # httpx 未安装 — 降级为 None,chat 接口报 503
    async_llm = None

artifact_store = ArtifactStore(
    ARTIFACT_STORE_DIR, max_inline_bytes=ARTIFACT_MAX_INLINE_BYTES,
    max_artifact_bytes=ARTIFACT_MAX_BYTES,
)
session_event_log = SessionEventLog(SESSION_EVENT_DIR)
job_manager = JobManager(JOB_STORE_DIR)
tool_registry = ToolRegistry()
# 页面与工作区工具注册
os.environ.setdefault("AGENT_WORKSPACE_ROOT", str(Path(__file__).resolve().parent))

# ── 注册内置工具(此前为空表:模型没有任何工具可调,"现在几点"只能让用户自己跑 date)──
def _register_builtin_tools() -> None:
    import datetime as _dt

    def _get_time(params):
        now = _dt.datetime.now().astimezone()
        return now.strftime("%Y-%m-%d %H:%M:%S %A (%Z)")

    tool_registry.add(
        name="get_time",
        handler=_get_time,
        description="获取当前系统日期和时间。用户询问现在几点/今天日期/星期几时调用。",
        parameters={"type": "object", "properties": {}},
        tags=["utility"],
        permission_level="allow",
    )
    try:
        from my_agent.tools.builtins.calculator import CalculatorTool
        _calc = CalculatorTool()
        tool_registry.add(
            name=_calc.name, handler=_calc.execute,
            description=_calc.description, parameters=_calc.parameters,
            tags=list(getattr(_calc, "tags", [])),
            permission_level=_calc.permission_level,
        )
    except Exception as _exc:  # pragma: no cover
        logger.warning("calculator tool unavailable: %s", _exc)
    # shell/file 工具有副作用,Web 场景默认不暴露;需要时经 ENABLE_SHELL_TOOL=1 显式开启
    if os.environ.get("ENABLE_SHELL_TOOL", "").strip() == "1":
        try:
            from my_agent.tools.builtins.shell import PowerShellTool
            _sh = PowerShellTool()
            tool_registry.add(name=_sh.name, handler=_sh.execute,
                              description=_sh.description, parameters=_sh.parameters,
                              permission_level=_sh.permission_level)
        except Exception as _exc:
            logger.warning("shell tool unavailable: %s", _exc)

    # File tools (read_file, list_files) - always enabled, read-only safe ops
    try:
        from my_agent.tools.builtins.file import (
            ReadFileTool, ListFilesTool, SearchFilesTool, SearchTextTool, ReadFileRangeTool, ReadJsonTool,
            FileInfoTool, GitStatusTool, GitDiffTool, RunTestsTool,
            ReadMultipleFilesTool,
        )
        for _tool_cls in (
            ReadFileTool, ListFilesTool, SearchFilesTool, SearchTextTool, ReadFileRangeTool, ReadJsonTool,
            FileInfoTool, GitStatusTool, GitDiffTool, RunTestsTool,
            ReadMultipleFilesTool,
        ):
            _tool = _tool_cls(job_manager) if _tool_cls is RunTestsTool else _tool_cls()
            tool_registry.add(
                name=_tool.name, handler=_tool.execute,
                description=_tool.description, parameters=_tool.parameters,
                tags=list(getattr(_tool, "tags", [])),
                permission_level=_tool.permission_level,
            )
    except Exception as _exc:
        logger.warning("file tools unavailable: %s", _exc)

    try:
        from my_agent.tools.builtins.artifact import ReadArtifactTool, SearchArtifactTool
        for _tool in (ReadArtifactTool(artifact_store), SearchArtifactTool(artifact_store)):
            tool_registry.add(
                name=_tool.name, handler=_tool.execute,
                description=_tool.description, parameters=_tool.parameters,
                tags=list(getattr(_tool, "tags", [])),
                permission_level=_tool.permission_level,
            )
    except Exception as _exc:  # pragma: no cover
        logger.warning("artifact tools unavailable: %s", _exc)

    try:
        from my_agent.tools.builtins.jobs import JobListTool, JobOutputTool, JobCancelTool
        for _tool in (JobListTool(job_manager), JobOutputTool(job_manager), JobCancelTool(job_manager)):
            tool_registry.add(
                name=_tool.name, handler=_tool.execute,
                description=_tool.description, parameters=_tool.parameters,
                tags=list(getattr(_tool, "tags", [])),
                permission_level=_tool.permission_level,
            )
    except Exception as _exc:  # pragma: no cover
        logger.warning("job tools unavailable: %s", _exc)


_register_builtin_tools()
hooks = HookRegistry()
hooks.register(HookPoint.LLM_END,
               cost_tracker.make_llm_end_hook(default_model=sync_llm.model))


# ── 多模型路由 + 租户预算 (全部由 env 驱动; 不配 = 完全保持原行为) ──
DEFAULT_TENANT_ID = "default"
BUDGET_ALERT_THRESHOLD = float(os.environ.get("BUDGET_ALERT_THRESHOLD", "0.8"))


def _env_json(name: str) -> Any:
    """读取一个 JSON 形态的 env; 缺失/非法都返回 None (降级为不启用)。"""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        logger.error("[CONFIG] %s is not valid JSON (%s) — ignored", name, e)
        return None


def _build_gateway() -> Optional[ModelGateway]:
    """按 MODEL_ROUTES_JSON / TENANT_TOKEN_BUDGETS_JSON 构造 ModelGateway。

    两个 env 都没配 → 返回 None, QueryEngine 不做任何预算/fallback 处理。
    """
    routes_cfg = _env_json("MODEL_ROUTES_JSON")
    budgets_cfg = _env_json("TENANT_TOKEN_BUDGETS_JSON")
    if not routes_cfg and not budgets_cfg:
        return None

    gw = ModelGateway()
    # routes 支持两种写法: [{"name":...}, ...] 或 {"name": {...}, ...}
    items: List[Dict[str, Any]] = []
    if isinstance(routes_cfg, dict):
        items = [{**v, "name": k} for k, v in routes_cfg.items()]
    elif isinstance(routes_cfg, list):
        items = [r for r in routes_cfg if isinstance(r, dict)]
    for item in items:
        try:
            gw.add_route(ModelRoute(
                name=item["name"],
                endpoint=item.get("endpoint", sync_llm.base_url),
                provider=item.get("provider", "openai"),
                context_window=int(item.get("context_window", 32768)),
                max_tokens=int(item.get("max_tokens", 4096)),
                priority=int(item.get("priority", 0)),
                cost_per_1m_input=float(item.get("cost_per_1m_input", 0.0)),
                cost_per_1m_output=float(item.get("cost_per_1m_output", 0.0)),
            ))
        except (KeyError, ValueError, TypeError) as e:
            logger.error("[CONFIG] bad MODEL_ROUTES_JSON entry %r: %s", item, e)

    if isinstance(budgets_cfg, dict):
        for tenant_id, max_tokens in budgets_cfg.items():
            try:
                gw.create_budget(str(tenant_id), int(max_tokens),
                                 warning_threshold=BUDGET_ALERT_THRESHOLD)
            except (ValueError, TypeError) as e:
                logger.error("[CONFIG] bad TENANT_TOKEN_BUDGETS_JSON entry "
                             "%r: %s", tenant_id, e)
    logger.info("[CONFIG] ModelGateway enabled: %d routes, %d token budgets",
                len(gw.routes), len(gw.budgets))
    return gw


def _build_router(gateway: Optional[ModelGateway]) -> Optional[RuleBasedRouter]:
    """按 ROUTING_RULES_JSON / DEFAULT_ROUTE_MODEL 构造 RuleBasedRouter。

    都没配 → 返回 None, QueryEngine._select_model 保持返回 None (原行为)。
    """
    rules_cfg = _env_json("ROUTING_RULES_JSON")
    default_model = (os.environ.get("DEFAULT_ROUTE_MODEL") or "").strip()
    if not rules_cfg and not default_model:
        return None

    rt = RuleBasedRouter(gateway=gateway)
    for item in (rules_cfg if isinstance(rules_cfg, list) else []):
        if not isinstance(item, dict):
            continue
        try:
            priority = item.get("priority", "MEDIUM")
            rt.add_rule(RouteRule(
                name=item.get("name") or f"rule-{len(rt.rules)}",
                model=item["model"],
                priority=(RoutingPriority[str(priority).upper()]
                          if not isinstance(priority, int)
                          else RoutingPriority(priority)),
                scene_patterns=item.get("scene_patterns"),
                tenant_ids=item.get("tenant_ids"),
                user_tags=item.get("user_tags"),
                request_types=item.get("request_types"),
                description=item.get("description"),
            ))
        except (KeyError, ValueError, TypeError) as e:
            logger.error("[CONFIG] bad ROUTING_RULES_JSON entry %r: %s", item, e)
    if default_model:
        rt.set_default_model(default_model)
    logger.info("[CONFIG] RuleBasedRouter enabled: %d rules, default=%s",
                len(rt.rules), default_model or "<none>")
    return rt


def _apply_tenant_cost_budgets() -> int:
    """TENANT_BUDGETS_JSON (USD/月) → cost_tracker.set_tenant_budget。"""
    cfg = _env_json("TENANT_BUDGETS_JSON")
    if not isinstance(cfg, dict):
        return 0
    applied = 0
    for tenant_id, budget in cfg.items():
        try:
            cost_tracker.set_tenant_budget(
                str(tenant_id), float(budget),
                alert_threshold=BUDGET_ALERT_THRESHOLD)
            applied += 1
        except (ValueError, TypeError) as e:
            logger.error("[CONFIG] bad TENANT_BUDGETS_JSON entry %r: %s",
                         tenant_id, e)
    return applied


model_gateway = _build_gateway()
model_router = _build_router(model_gateway)
BUDGET_POLICY = BudgetPolicy.coerce(os.environ.get("BUDGET_POLICY"))

engine = QueryEngine(
    system_prompt=SYSTEM_PROMPT,
    tool_registry=tool_registry,
    hooks=hooks,
    router=model_router,
    gateway=model_gateway,
    budget_policy=BUDGET_POLICY,
    context_window=int(os.environ.get("CONTEXT_WINDOW", "262144")),
    # Reserve output headroom explicitly in production.  The upstream server
    # applies max_tokens against its context window, so a 512-token default can
    # still produce a rejected 128K request during long workspace exploration.
    reserved_output_tokens=int(os.environ.get("RESERVED_OUTPUT_TOKENS", "8192")),
    artifact_store=artifact_store,
    event_log=session_event_log,
)

# Context Compaction (DSH-style)
compaction_config = CompactionConfig(
    threshold_ratio=0.7,
    retain_ratio=0.16,
    summarization_provider=os.getenv("COMPACTION_PROVIDER", ""),
    summarization_model=os.getenv("COMPACTION_MODEL", ""),
    max_tokens=8192,
    auto=True,
)
_compaction_engine = CompactionEngine(engine, compaction_config)
engine._compaction_engine = _compaction_engine
if async_llm is not None:
    async_llm.idle_timeout = LLM_IDLE_TIMEOUT_SECONDS
    engine.set_async_llm(async_llm.achat, async_llm.astream)
# SA-01: 注入工具调用审计记录器
engine.set_tool_recorder(tool_call_recorder)


a2a_hub: Optional[A2AHub] = None


def _get_a2a_hub() -> Optional[A2AHub]:
    return a2a_hub


def _sync_call(messages, tools):
    data = sync_llm.chat(messages, tools=tools)

    class _Obj:
        def __init__(self, d):
            self.data = d
            self.choices = [_Choice(c) for c in d.get("choices", [])]
            self.usage = d.get("usage", {})

    class _Choice:
        def __init__(self, c):
            self.finish_reason = c.get("finish_reason")
            self.message = _Msg(c.get("message", {}))

    class _Msg:
        def __init__(self, m):
            self.role = m.get("role", "assistant")
            self.content = m.get("content", "")
            self.tool_calls = [_TC(tc) for tc in (m.get("tool_calls") or [])]

    class _TC:
        def __init__(self, tc):
            self.id = tc.get("id", "")
            self.function = type("F", (), {
                "name": tc.get("function", {}).get("name", ""),
                "arguments": tc.get("function", {}).get("arguments", "{}"),
            })()

    return _Obj(data)


engine.set_llm(_sync_call)

def _engine_arun_with_session(message: str, *, session: SessionState,
                              ctx: QueryContext, session_id: str,
                              llm_idle_timeout: Optional[float] = None):
    """Call the engine while remaining compatible with legacy test/adaptor mocks.

    The production engine accepts ``session_id`` so runtime events and retained
    artifacts can be scoped correctly.  Older integrations may still expose
    the pre-session-id signature; omit the optional keyword for those callers.
    """
    # 使用 DSH 状态机版本
    return engine.arun_with_dsh(message, session=session, ctx=ctx,
                                 max_tool_calls=50, session_id=session_id,
                                 llm_idle_timeout=llm_idle_timeout)

# 兼容旧 SimpleAgent (上传包可能缺依赖) — 仅用于遗留端点
try:
    from my_agent import SimpleAgent  # type: ignore
    agent = SimpleAgent()
except Exception as _e:  # noqa: BLE001
    logger.warning("SimpleAgent unavailable (%s); legacy endpoints degrade", _e)
    agent = None


# ── 后台任务: AlertService 周期检查 (30s) ────────────────────
def _runtime_retention_policy() -> Dict[str, Any]:
    return {
        "interval_seconds": RUNTIME_RETENTION_INTERVAL_SECONDS,
        "artifacts": {
            "ttl_seconds": ARTIFACT_RETENTION_TTL_SECONDS,
            "max_total_bytes": ARTIFACT_RETENTION_MAX_BYTES,
        },
        "session_events": {
            "ttl_seconds": SESSION_EVENT_RETENTION_TTL_SECONDS,
            "max_total_bytes": SESSION_EVENT_RETENTION_MAX_BYTES,
        },
        "jobs": {
            "ttl_seconds": JOB_RETENTION_TTL_SECONDS,
            "max_total_output_bytes": JOB_RETENTION_MAX_OUTPUT_BYTES,
        },
    }


def _runtime_retention_stats() -> Dict[str, Any]:
    return {
        "artifacts": artifact_store.stats(),
        "session_events": session_event_log.stats(),
        "jobs": job_manager.stats(),
    }


def _run_runtime_retention() -> Dict[str, Any]:
    """Apply retention only to completed data; live requests and jobs are untouched."""
    return {
        "timestamp": time.time(),
        "artifacts": artifact_store.cleanup(
            ARTIFACT_RETENTION_TTL_SECONDS, ARTIFACT_RETENTION_MAX_BYTES),
        "session_events": session_event_log.cleanup(
            SESSION_EVENT_RETENTION_TTL_SECONDS, SESSION_EVENT_RETENTION_MAX_BYTES),
        "jobs": job_manager.cleanup(
            JOB_RETENTION_TTL_SECONDS, JOB_RETENTION_MAX_OUTPUT_BYTES),
    }


async def _runtime_retention_loop(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            report = await asyncio.to_thread(_run_runtime_retention)
            removed = sum(int(report[name].get("removed", 0))
                          for name in ("artifacts", "session_events", "jobs"))
            if removed:
                logger.info("runtime retention removed %d expired/capacity records", removed)
        except asyncio.CancelledError:
            break
        except Exception as exc:  # noqa: BLE001
            logger.warning("runtime retention loop error: %s", exc)
        try:
            await asyncio.wait_for(stop.wait(), timeout=RUNTIME_RETENTION_INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            continue


async def _periodic_persistence_loop(stop: asyncio.Event, interval: int = 60) -> None:
    """定期持久化所有活跃会话，防止服务重启丢失未落盘数据。"""
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass
        if stop.is_set():
            break
        try:
            persisted = await asyncio.to_thread(session_manager.persist_all)
            if persisted:
                logger.debug("periodic persistence: persisted %d sessions", persisted)
        except Exception as e:  # noqa: BLE001
            logger.warning("periodic persistence failed: %s", e)
        # 工具调用审计也随周期刷盘，避免进程被强杀时内存缓冲里的记录丢失
        try:
            await asyncio.to_thread(tool_call_recorder.flush_to_sqlite)
        except Exception as e:  # noqa: BLE001
            logger.warning("periodic tool_call flush failed: %s", e)


async def _alert_loop():
    while True:
        try:
            await asyncio.sleep(30)
            await asyncio.to_thread(alert_service.check_and_alert)
            await asyncio.to_thread(_check_tenant_budget_alerts)
        except asyncio.CancelledError:
            break
        except Exception as e:  # noqa: BLE001
            logger.warning("alert loop error: %s", e)


def _check_tenant_budget_alerts() -> List[Dict[str, Any]]:
    """租户成本预算告警巡检 (无预算配置时是零成本 no-op)。"""
    if not cost_tracker.tenant_budgets:
        return []
    try:
        alerts = cost_tracker.check_budget_alerts()
    except Exception as e:  # noqa: BLE001
        logger.warning("check_budget_alerts failed: %s", e)
        return []
    for a in alerts:
        logger.warning("[BUDGET ALERT] tenant=%s %s (used=%.4f/%.4f USD)",
                       a.get("tenant_id"), a.get("message"),
                       a.get("cost_used", 0.0), a.get("budget_limit", 0.0))
    return alerts


# ── Application Lifecycle ────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("[STARTUP] SimpleAgent v2.1 starting...")
    if not ConfigValidator.validate():
        # 配置不完整时降级运行,由 /api/ready 报告 not-ready (不再 sys.exit,
        # 避免在编排环境反复 crashloop 掩盖真实错误日志)
        logger.error("[STARTUP] configuration invalid — running degraded; "
                     "/api/ready will report not ready")
    applied = _apply_tenant_cost_budgets()
    if applied:
        logger.info("[STARTUP] applied %d tenant cost budgets (USD/month)", applied)
    restored = await asyncio.to_thread(session_manager.restore_recent, 50)
    logger.info("[STARTUP] restored %d recent sessions", restored)
    health_stop = asyncio.Event()
    health_task = asyncio.create_task(_health_llm_refresh_loop(health_stop))
    retention_stop = asyncio.Event()
    retention_task = asyncio.create_task(_runtime_retention_loop(retention_stop))
    persist_stop = asyncio.Event()
    persist_task = asyncio.create_task(_periodic_persistence_loop(persist_stop, interval=60))
    alert_task = asyncio.create_task(_alert_loop())
    global a2a_hub
    a2a_hub = build_hub_from_env(engine)
    logger.info("[STARTUP] A2A hub ready (agents=%s, db=%s)",
                len(a2a_hub.remote_agents), a2a_hub.local.store._db_path)
    logger.info("[STARTUP] ready to accept requests")

    yield

    # ── shutdown: uvicorn 负责停止接受新连接; 应用侧 drain 在途请求 ──
    logger.info("[SHUTDOWN] draining %d in-flight requests (max %.0fs)",
                _inflight.count, SHUTDOWN_DRAIN_SECONDS)
    deadline = time.monotonic() + SHUTDOWN_DRAIN_SECONDS
    while _inflight.count > 0 and time.monotonic() < deadline:
        await asyncio.sleep(0.2)
    health_stop.set()
    health_task.cancel()
    try:
        await health_task
    except asyncio.CancelledError:
        pass
    retention_stop.set()
    retention_task.cancel()
    try:
        await retention_task
    except asyncio.CancelledError:
        pass
    persist_stop.set()
    persist_task.cancel()
    try:
        await persist_task
    except asyncio.CancelledError:
        pass
    alert_task.cancel()
    try:
        await alert_task
    except asyncio.CancelledError:
        pass
    persisted = await asyncio.to_thread(session_manager.persist_all)
    logger.info("[SHUTDOWN] persisted %d sessions", persisted)
    try:
        cost_tracker.flush_to_sqlite()
    except Exception as e:  # noqa: BLE001
        logger.warning("[SHUTDOWN] cost flush failed: %s", e)
    try:
        tool_call_recorder.flush_to_sqlite()
    except Exception as e:  # noqa: BLE001
        logger.warning("[SHUTDOWN] tool_call flush failed: %s", e)
    if a2a_hub is not None:
        await asyncio.to_thread(a2a_hub.shutdown)
        a2a_hub = None
    if async_llm is not None:
        await async_llm.aclose()
    await asyncio.to_thread(_sqlite_store.close)
    logger.info("[SHUTDOWN] cleanup complete")


class UTF8JSONResponse(JSONResponse):
    def render(self, content):
        return json.dumps(content, ensure_ascii=False).encode("utf-8")


app = FastAPI(
    title="SimpleAgent v2.1",
    description="Production-hardened AI agent with FastAPI (P6)",
    version="2.1.0",
    lifespan=lifespan,
    default_response_class=UTF8JSONResponse,
)
app.add_middleware(CorrelationIDMiddleware)
register_a2a_routes(app, _get_a2a_hub)

web_dir = Path(__file__).parent / "web"
web_dir.mkdir(exist_ok=True)


# ── 租户解析 ─────────────────────────────────────────────────
_TENANT_CLAIM_KEYS = ("tenant_id", "tenant", "org_id", "org")


def _resolve_tenant_id(claims: Optional[Dict[str, Any]],
                       headers: Optional[Dict[str, str]] = None) -> str:
    """从 JWT claims / X-Tenant-Id 头解出租户; 都没有则归到 "default"。"""
    for key in _TENANT_CLAIM_KEYS:
        value = (claims or {}).get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    header_value = (headers or {}).get("x-tenant-id", "")
    if header_value.strip():
        return header_value.strip()
    return DEFAULT_TENANT_ID


# ── HTTP 中间件: 限流 + 在途计数 + 请求计量 ───────────────────
@app.middleware("http")
async def http_governance_middleware(request: Request, call_next):
    """Apply request context, rate limiting, and low-cardinality HTTP metrics."""
    hdrs: Dict[str, str] = {}
    try:
        hdrs = {k.decode().lower(): v.decode() for k, v in request.scope.get("headers", [])}
        uid, claims = auth_mod.resolve_user_id_from_headers(hdrs)
    except Exception:  # noqa: BLE001
        uid, claims = auth_mod.ANONYMOUS_USER_ID, {}
    request.state.user_id = uid
    request.state.user_claims = claims
    request.state.tenant_id = _resolve_tenant_id(claims, hdrs)

    rate_limit_exempt = (
        not request.url.path.startswith("/api/")
        or request.url.path.startswith("/healthz")
        or request.url.path.startswith("/dashboard")
        or request.url.path in {
            "/api/health", "/api/ready", "/api/metrics", "/api/observability",
            "/api/costs", "/api/tools", "/api/sessions", "/api/memories",
            "/api/budgets", "/api/routing",
        }
    )

    _inflight.inc()
    _request_counter["total"] += 1
    start_time = time.time()
    status_code = 500
    try:
        if not rate_limit_exempt:
            client_ip = request.client.host if request.client else "unknown"
            if not _rate_limiter.is_allowed(client_ip):
                response = JSONResponse(
                    status_code=429,
                    content={"error": "Rate limit exceeded",
                             "retry_after": _rate_limiter.window},
                    headers={"Retry-After": str(_rate_limiter.window)},
                )
            else:
                response = await call_next(request)
        else:
            response = await call_next(request)
        status_code = response.status_code
        elapsed = time.time() - start_time
        response.headers["X-Response-Time"] = f"{elapsed * 1000:.1f}ms"
        return response
    except Exception:
        status_code = 500
        raise
    finally:
        elapsed_ms = (time.time() - start_time) * 1000
        if status_code >= 500:
            _request_counter["errors"] += 1
        try:
            route = request.scope.get("route")
            endpoint = getattr(route, "path", None) or request.url.path
            record_http_request(endpoint, status_code, elapsed_ms,
                                method=request.method)
        except Exception:  # noqa: BLE001
            pass
        _inflight.dec()


# ── Models ───────────────────────────────────────────────────
class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    stream: bool = False
    session_id: Optional[str] = None
    user_id: Optional[str] = None  # 可选; 若缺省由中间件从 JWT/X-User-Id 解出
    scene: Optional[str] = None
    max_tokens_budget: int = 0
    # Optional server-enforced JSON Schema contract for non-streaming responses.
    response_schema: Optional[Dict[str, Any]] = None


class SteerRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    session_id: str = Field(min_length=1)
    mode: str = Field(default="next_turn")


class CancelRequest(BaseModel):
    session_id: str = Field(default="")


class LoginRequest(BaseModel):
    username: str
    password: Optional[str] = None


class SecurityRequest(BaseModel):
    text: str


class SummaryRequest(BaseModel):
    messages: List[Dict[str, str]]


class SentimentRequest(BaseModel):
    text: str
    session_id: str = "anonymous"


# ── 用户身份端点 ─────────────────────────────────────────────
@app.post("/api/auth/login")
async def auth_login(req: LoginRequest):
    """首登即注册: username → user_id, 签发 JWT。可选密码 (pbkdf2)。"""
    if not req.username.strip():
        raise HTTPException(400, "username required")
    try:
        rec = await asyncio.to_thread(
            user_store.login_or_register, req.username, req.password)
    except AuthError as e:
        raise HTTPException(401, str(e))
    token = auth_mod.issue_token(rec.user_id, username=rec.username)
    return {
        "user_id": rec.user_id,
        "username": rec.username,
        "has_password": rec.has_password,
        "token": token,
        "token_type": "Bearer",
    }


@app.get("/api/auth/me")
async def auth_me(request: Request):
    """返回当前解析出的 user_id (匿名亦返回)。"""
    uid = getattr(request.state, "user_id", auth_mod.ANONYMOUS_USER_ID)
    claims = getattr(request.state, "user_claims", {})
    rec = await asyncio.to_thread(user_store.get_user, uid) if uid != auth_mod.ANONYMOUS_USER_ID else None
    return {
        "user_id": uid,
        "username": (rec.username if rec else claims.get("username", "")),
        "authenticated": uid != auth_mod.ANONYMOUS_USER_ID,
    }


@app.get("/api/sessions")
async def list_user_sessions(request: Request, limit: int = 50):
    """当前 user 的历史会话列表 (user_id 硬过滤)。"""
    uid = getattr(request.state, "user_id", auth_mod.ANONYMOUS_USER_ID)
    sessions = await asyncio.to_thread(session_manager.list_user_sessions, uid, limit)
    return {"user_id": uid, "sessions": sessions, "total": len(sessions)}


@app.get("/api/session/{session_id}")
async def get_session_messages(request: Request, session_id: str):
    """返回单个会话的 user/assistant 消息列表 (user_id 归属校验)。

    优先读内存中的活跃会话 (刚聊过、未落盘的记录也能取到)，
    否则回退到持久化快照 (session_snapshots)。会话若已记录 owner
    且与当前 user 不符则拒绝，防止跨用户读取。
    """
    uid = getattr(request.state, "user_id", auth_mod.ANONYMOUS_USER_ID)
    info = await asyncio.to_thread(_sqlite_store.get_session_info, session_id)
    owner = (info or {}).get("user_id")
    if owner and owner != uid:
        raise HTTPException(403, "session does not belong to current user")

    def _collect() -> List[Dict[str, Any]]:
        state = session_manager.get(session_id)
        if state is not None:
            rows = [{"role": getattr(getattr(m, "role", None), "value", ""),
                     "content": m.content or ""} for m in state.messages]
        else:
            rows = _sqlite_store.load_session_messages(session_id)
        out: List[Dict[str, Any]] = []
        for r in rows:
            role = r.get("role")
            if role in ("user", "assistant"):
                out.append({"role": role, "content": r.get("content", "") or ""})
        return out

    messages = await asyncio.to_thread(_collect)
    
    # Check if we have user messages (conversation anchor)
    has_user_msg = any(m.get("role") == "user" for m in messages)
    original_msg_count = (info or {}).get("message_count", 0)
    
    # If no user messages but session claims to have messages, add a system notice
    if not has_user_msg and original_msg_count > 0 and messages:
        # Only assistant/system messages remain - history was corrupted (e.g., compaction lost user msgs)
        messages.insert(0, {
            "role": "system",
            "content": f"⚠️ 会话历史不完整：数据库记录 {original_msg_count} 条消息，但用户提问已丢失（可能因早期压缩策略导致）。仅显示剩余助手回复。"
        })
    elif not has_user_msg and original_msg_count > 0 and not messages:
        # Session tracked messages but no snapshots at all - persistence gap
        messages.append({
            "role": "system",
            "content": f"⚠️ 会话记录丢失：数据库记录 {original_msg_count} 条消息，但快照为空（可能因服务重启未及时持久化）。"
        })
    
    return {
        "session_id": session_id,
        "user_id": owner or uid,
        "title": (info or {}).get("title", "") or "",
        "messages": messages,
        "total": len(messages),
    }


def _ensure_session_owner(request: Request, session_id: str) -> str:
    """Enforce the same session ownership boundary for runtime diagnostics."""
    uid = getattr(request.state, "user_id", auth_mod.ANONYMOUS_USER_ID)
    info = _sqlite_store.get_session_info(session_id)
    owner = (info or {}).get("user_id")
    if owner and owner != uid:
        raise HTTPException(403, "session does not belong to current user")
    return uid


@app.get("/api/sessions/{session_id}/events")
@auth_required
async def get_session_events(request: Request, session_id: str, limit: int = 100):
    _ensure_session_owner(request, session_id)
    events = await asyncio.to_thread(session_event_log.list, session_id, limit)
    return {"session_id": session_id, "events": events, "total": len(events)}


@app.get("/api/artifacts/{artifact_id}")
@auth_required
async def get_artifact(request: Request, artifact_id: str, session_id: str):
    _ensure_session_owner(request, session_id)
    try:
        data = await asyncio.to_thread(artifact_store.describe, artifact_id, session_id)
    except PermissionError:
        raise HTTPException(403, "artifact does not belong to current session")
    except KeyError as exc:
        raise HTTPException(404, str(exc))
    return data


@app.get("/api/artifacts/{artifact_id}/content")
@auth_required
async def read_artifact(request: Request, artifact_id: str, session_id: str,
                        offset: int = 0, limit: int = 12000):
    _ensure_session_owner(request, session_id)
    try:
        return await asyncio.to_thread(artifact_store.read, artifact_id, offset, limit, session_id)
    except PermissionError:
        raise HTTPException(403, "artifact does not belong to current session")
    except KeyError as exc:
        raise HTTPException(404, str(exc))
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/artifacts/{artifact_id}/search")
@auth_required
async def search_artifact(request: Request, artifact_id: str, session_id: str,
                          query: str, limit: int = 50):
    _ensure_session_owner(request, session_id)
    try:
        return await asyncio.to_thread(artifact_store.search, artifact_id, query, session_id, limit)
    except PermissionError:
        raise HTTPException(403, "artifact does not belong to current session")
    except KeyError as exc:
        raise HTTPException(404, str(exc))
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/jobs")
@auth_required
async def list_jobs(request: Request, session_id: str = "", limit: int = 50):
    if session_id:
        _ensure_session_owner(request, session_id)
    return {"session_id": session_id, "jobs": await asyncio.to_thread(job_manager.list, session_id, limit)}


@app.get("/api/jobs/{job_id}")
@auth_required
async def get_job(request: Request, job_id: str, session_id: str):
    _ensure_session_owner(request, session_id)
    job = await asyncio.to_thread(job_manager.get, job_id, session_id)
    if job is None:
        raise HTTPException(404, "job 不存在或不属于当前会话")
    return job


@app.get("/api/jobs/{job_id}/output")
@auth_required
async def get_job_output(request: Request, job_id: str, session_id: str,
                         offset: int = 0, limit: int = 12000):
    _ensure_session_owner(request, session_id)
    try:
        return await asyncio.to_thread(job_manager.read_output, job_id, session_id, offset, limit)
    except KeyError as exc:
        raise HTTPException(404, str(exc))
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/jobs/{job_id}/cancel")
@auth_required
async def cancel_job(request: Request, job_id: str, session_id: str):
    _ensure_session_owner(request, session_id)
    try:
        return await asyncio.to_thread(job_manager.cancel, job_id, session_id)
    except KeyError as exc:
        raise HTTPException(404, str(exc))


@app.get("/api/memories")
async def list_user_memories(request: Request, limit: int = 100):
    """当前 user 的长期记忆列表 (调试/透明化用, user_id 硬过滤)。"""
    uid = getattr(request.state, "user_id", auth_mod.ANONYMOUS_USER_ID)
    mems = await asyncio.to_thread(user_memory.list_memories, uid, limit)
    return {"user_id": uid, "memories": mems, "total": len(mems)}


# ── 长期记忆提炼调度 ─────────────────────────────────────────
def _dialog_snapshot(session) -> List[Dict[str, Any]]:
    """取会话中 user/assistant 对话消息 (排除 system/tool), 供事实提炼。"""
    out: List[Dict[str, Any]] = []
    for m in getattr(session, "messages", []):
        role = getattr(getattr(m, "role", None), "value", None)
        if role in ("user", "assistant"):
            out.append({"role": role, "content": m.content or ""})
    return out


def _extract_memories_sync(user_id: str, snapshot: List[Dict[str, Any]]) -> None:
    if not snapshot:
        return
    try:
        user_memory.extract_and_store(user_id, snapshot)
    except Exception as e:  # noqa: BLE001
        logger.warning("memory extraction failed for %s: %s", user_id, e)


# Keep strong references until background persistence tasks finish.  Without this
# set an eagerly-created task can be garbage-collected while a slow SQLite write
# is still running.
_stream_persist_tasks = set()


async def _persist_stream_session(session_id: str, user_id: str, session) -> None:
    """Persist a completed/partial stream without blocking the client stream.

    ``asyncio.to_thread`` keeps SQLite off the event loop and ``wait_for`` bounds
    the bookkeeping work.  A timeout here is logged as a durability warning; it
    must not turn an already-delivered answer into a client-side hang.
    """
    try:
        await asyncio.wait_for(
            asyncio.to_thread(session_manager.persist_session, session_id),
            timeout=STREAM_PERSIST_TIMEOUT_SECONDS,
        )
        _schedule_memory_extraction(user_id, session)
    except asyncio.TimeoutError:
        logger.error(
            "stream session persistence timed out after %.1fs: %s",
            STREAM_PERSIST_TIMEOUT_SECONDS,
            session_id,
        )
    except Exception:  # noqa: BLE001
        logger.exception("failed to persist streamed session %s", session_id)


def _schedule_stream_persistence(session_id: str, user_id: str, session) -> None:
    """Schedule bounded stream persistence and return immediately."""
    try:
        task = asyncio.create_task(
            _persist_stream_session(session_id, user_id, session),
            name=f"persist-stream:{session_id}",
        )
    except RuntimeError:
        # This path is mainly useful during shutdown/tests without a running loop.
        logger.warning("no running loop for streamed session persistence: %s", session_id)
        return
    _stream_persist_tasks.add(task)
    task.add_done_callback(_stream_persist_tasks.discard)


def _schedule_memory_extraction(user_id: str, session) -> None:
    """把提炼丢到线程池后台执行, 不阻塞请求 (匿名用户跳过)。"""
    if user_id == auth_mod.ANONYMOUS_USER_ID:
        return
    snapshot = _dialog_snapshot(session)
    try:
        asyncio.get_running_loop().create_task(
            asyncio.to_thread(_extract_memories_sync, user_id, snapshot))
    except RuntimeError:
        _extract_memories_sync(user_id, snapshot)


# ── /api/chat ────────────────────────────────────────────────
def _sanitize_message(message: str) -> str:
    pii_result = pii_redact(message)
    prompt_result = prompt_scan(message)
    safe_message = pii_result.redacted_text
    if not prompt_result.is_safe:
        safe_message = prompt_result.cleaned
        logger.warning("Prompt injection detected: %s", prompt_result.threats)
    if pii_result.found_pii:
        pii_scan(message)  # logs warning
    return safe_message


def _idempotency_scope(request: Request, user_id: str) -> str:
    tenant_id = getattr(request.state, "tenant_id", DEFAULT_TENANT_ID)
    return f"{tenant_id}:{user_id}"


def _idempotency_request_hash(req: ChatRequest, safe_message: str) -> str:
    # Only the digest is persisted; the original user message is never stored
    # in the idempotency table.
    payload = {
        "message": safe_message,
        "stream": bool(req.stream),
        "session_id": req.session_id,
        "user_id": req.user_id,
        "scene": req.scene,
        "max_tokens_budget": int(req.max_tokens_budget),
        "response_schema": req.response_schema,
    }
    return idempotency_store.fingerprint(payload)


def _validate_response_schema(schema: Optional[Dict[str, Any]]) -> None:
    if schema is None:
        return
    if not isinstance(schema, dict):
        raise HTTPException(422, "response_schema must be a JSON object")
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise HTTPException(422, f"invalid response_schema: {exc.message}") from exc


def _structured_output_directive(schema: Dict[str, Any]) -> str:
    contract = json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
    return (
        "You must return exactly one JSON value that validates against the following "
        "JSON Schema. Do not use Markdown fences, explanations, or any extra text. "
        "Do not call tools for this request. JSON Schema: " + contract
    )


def _extract_json_value(text: str) -> tuple[Any, Optional[str]]:
    try:
        return json.loads(text.strip()), None
    except json.JSONDecodeError as exc:
        return None, f"invalid JSON: {exc.msg} (line {exc.lineno}, column {exc.colno})"


def _validate_structured_reply(text: str, schema: Dict[str, Any]) -> tuple[Any, Optional[str]]:
    value, error = _extract_json_value(text)
    if error is not None:
        return value, error
    try:
        Draft202012Validator(schema).validate(value)
    except ValidationError as exc:
        return value, f"schema validation failed: {exc.message}"
    return value, None


def _structured_retry_prompt(message: str, validation_error: str) -> str:
    return (
        f"{message}\n\nYour previous response did not satisfy the JSON contract "
        f"({validation_error}). Return a corrected JSON value only."
    )


def _replay_idempotency_response(result) -> Response:
    headers = {"X-Idempotency-Replayed": "true"}
    if result.content_type:
        headers["Content-Type"] = result.content_type
    return Response(
        content=result.response_body or "",
        status_code=result.status_code,
        headers=headers,
        media_type=None,
    )


@app.post("/api/chat")
@auth_required
async def chat(request: Request, req: ChatRequest):
    if not req.message.strip():
        raise HTTPException(400, "Empty message")
    if async_llm is None:
        raise HTTPException(503, "async LLM client unavailable (httpx not installed)")
    if req.response_schema is not None and req.stream:
        raise HTTPException(400, "response_schema is currently supported only when stream=false")
    _validate_response_schema(req.response_schema)

    safe_message = _sanitize_message(req.message)
    user_id = (req.user_id or getattr(request.state, "user_id", None)
               or auth_mod.ANONYMOUS_USER_ID)
    idem_key = request.headers.get("Idempotency-Key", "").strip()
    if len(idem_key) > IDEMPOTENCY_KEY_MAX_LENGTH:
        raise HTTPException(
            400,
            f"Idempotency-Key must be at most {IDEMPOTENCY_KEY_MAX_LENGTH} characters",
        )
    idem_scope = _idempotency_scope(request, user_id)
    idem_token: Optional[str] = None
    idem_claimed = False

    if req.session_id:
        info = await asyncio.to_thread(_sqlite_store.get_session_info, req.session_id)
        owner = (info or {}).get("user_id")
        if owner and owner != "anonymous" and owner != user_id:
            raise HTTPException(403, "session does not belong to current user")

    if idem_key:
        try:
            claim = await asyncio.to_thread(
                idempotency_store.claim,
                idem_scope,
                idem_key,
                _idempotency_request_hash(req, safe_message),
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("idempotency store unavailable")
            raise HTTPException(503, "idempotency store unavailable") from exc
        if claim.status == "replay":
            obs_metrics.increment_counter("chat_idempotency_replays")
            return _replay_idempotency_response(claim)
        if claim.status == "conflict":
            obs_metrics.increment_counter("chat_idempotency_conflicts")
            raise HTTPException(409, "Idempotency-Key was already used with a different request")
        if claim.status == "in_progress":
            obs_metrics.increment_counter("chat_idempotency_in_progress")
            raise HTTPException(
                409,
                "A request with this Idempotency-Key is already in progress",
                headers={"Retry-After": "1"},
            )
        idem_token = claim.token
        idem_claimed = bool(idem_token)

    def release_idempotency() -> None:
        if idem_key and idem_token:
            try:
                idempotency_store.release(idem_scope, idem_key, idem_token)
            except Exception:  # noqa: BLE001
                logger.exception("failed to release idempotency lease")

    try:
        structured_request = req.response_schema is not None
        if structured_request:
            # Schema requests are isolated from history and recalled memory so that
            # conversational context cannot contaminate the JSON contract.
            session_id = req.session_id or new_session_id()
            session = SessionState.create(_structured_output_directive(req.response_schema))
        else:
            try:
                session_id, session = session_manager.get_or_create(req.session_id, user_id=user_id)
            except PermissionError:
                raise HTTPException(403, "session does not belong to current user")

            # Build user-memory context without making memory availability a request dependency.
            # Retrieval can call remote embedding/reranking services.  Bound the
            # request-side wait so a slow memory provider never prevents the
            # model from starting its response.  The worker may finish later,
            # but its result is deliberately ignored after the deadline.
            try:
                background = await asyncio.wait_for(
                    asyncio.to_thread(
                        user_memory.build_background_block, user_id, safe_message),
                    timeout=MEMORY_RECALL_TIMEOUT_SECONDS,
                )
                # 每轮都重写 system：拿到背景就带上，没有背景也要清掉上一轮残留的背景。
                session.update_system(
                    compose_system_prompt(SYSTEM_PROMPT, user_background=background or ""))
            except asyncio.TimeoutError:
                obs_metrics.increment_counter("user_memory_recall_timeouts")
                logger.warning(
                    "user memory recall timed out after %.1fs; continuing without memory",
                    MEMORY_RECALL_TIMEOUT_SECONDS,
                )
                session.update_system(compose_system_prompt(SYSTEM_PROMPT))
            except Exception as e:  # noqa: BLE001
                obs_metrics.increment_counter("user_memory_recall_failures")
                logger.warning("user memory recall failed; continuing without memory: %s", e)
                session.update_system(compose_system_prompt(SYSTEM_PROMPT))

        ctx = QueryContext(
            request_id=_request_id_var.get(),
            user_id=user_id,
            tenant_id=getattr(request.state, "tenant_id", DEFAULT_TENANT_ID),
            scene=req.scene,
            max_tokens_budget=req.max_tokens_budget,
            metadata={"tools_enabled": not structured_request},
        )

        if req.stream:
            async def sse_gen():
                chunks: List[str] = []
                stream_completed = False
                try:
                    agen = engine.arun_stream_with_dsh(safe_message, session=session,
                                                       ctx=ctx, session_id=session_id,
                                                       llm_idle_timeout=LLM_IDLE_TIMEOUT_SECONDS,
                                                       max_tool_calls=50)
                    async for frame in agen:
                        if await request.is_disconnected():
                            logger.info("client disconnected; cancelling stream")
                            await agen.aclose()
                            break
                        if isinstance(frame, dict) and "session_id" not in frame:
                            frame = {**frame, "session_id": session_id}
                        chunk = f"data: {json.dumps(frame, ensure_ascii=False)}\n\n"
                        chunks.append(chunk)
                        yield chunk
                    else:
                        stream_completed = True
                except BudgetExceededError as e:
                    obs_metrics.increment_counter("chat_budget_rejections")
                    err = {"error": str(e), "session_id": session_id, "done": True,
                           "stop_reason": "budget_exceeded",
                           "tenant_id": ctx.tenant_id}
                    chunk = f"data: {json.dumps(err, ensure_ascii=False)}\n\n"
                    chunks.append(chunk)
                    yield chunk
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    obs_metrics.increment_counter("chat_errors")
                    err = {"error": str(e), "session_id": session_id, "done": True,
                           "stop_reason": "error"}
                    chunk = f"data: {json.dumps(err, ensure_ascii=False)}\n\n"
                    chunks.append(chunk)
                    yield chunk
                finally:
                    # The answer is already fully generated at this point.  Send the
                    # terminal frame before SQLite persistence so a slow/locked DB
                    # cannot leave the browser waiting forever.  Persistence is
                    # bounded and continues in a tracked background task.
                    if stream_completed:
                        done_chunk = "data: [DONE]\n\n"
                        chunks.append(done_chunk)
                        if idem_key and idem_token:
                            body = "".join(chunks)
                            try:
                                finalized = await asyncio.wait_for(
                                    asyncio.to_thread(
                                        idempotency_store.finalize,
                                        idem_scope, idem_key, idem_token, body,
                                        200, "text/event-stream",
                                    ),
                                    timeout=IDEMPOTENCY_FINALIZE_TIMEOUT_SECONDS,
                                )
                                if not finalized:
                                    logger.warning("idempotency finalize lost lease for key=%s", idem_key)
                            except Exception:  # noqa: BLE001
                                logger.exception("failed to finalize streamed idempotency key=%s", idem_key)
                        _schedule_stream_persistence(session_id, user_id, session)
                        yield done_chunk
                    else:
                        # Partial/error streams are also persisted best-effort, but
                        # their idempotency lease must remain retryable.
                        _schedule_stream_persistence(session_id, user_id, session)
                        release_idempotency()

            stream_headers = {
                "Cache-Control": "no-cache", "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            }
            if idem_key:
                stream_headers["Idempotency-Key"] = idem_key
            return StreamingResponse(
                sse_gen(), media_type="text/event-stream", headers=stream_headers)

        start_time = time.time()
        try:
            result = await asyncio.wait_for(
                _engine_arun_with_session(
                    safe_message, session=session, ctx=ctx, session_id=session_id,
                    llm_idle_timeout=LLM_IDLE_TIMEOUT_SECONDS),
                timeout=REQUEST_TIMEOUT_SECONDS)
        except BudgetExceededError as e:
            obs_metrics.increment_counter("chat_budget_rejections")
            logger.warning("budget rejection for tenant=%s: %s", ctx.tenant_id, e)
            raise HTTPException(402, str(e))
        except asyncio.TimeoutError:
            obs_metrics.increment_counter("chat_timeouts")
            raise HTTPException(
                504, f"request timed out after {REQUEST_TIMEOUT_SECONDS:.0f}s")
        except Exception as e:  # noqa: BLE001
            obs_metrics.increment_counter("chat_errors")
            release_idempotency()
            return UTF8JSONResponse({"error": str(e), "session_id": session_id},
                                    status_code=500)

        elapsed_ms = (time.time() - start_time) * 1000
        obs_metrics.increment_counter("chat_requests")
        obs_metrics.observe_histogram("request_latency", elapsed_ms)

        if not structured_request:
            try:
                await asyncio.to_thread(session_manager.persist_session, session_id)
                _schedule_memory_extraction(user_id, session)
            except Exception:
                logger.exception("failed to persist session %s", session_id)
                release_idempotency()
                raise HTTPException(500, "failed to persist session")

        reply = result.get("content", "")
        structured_output: Any = None
        structured_attempts = 0
        structured_first_pass_valid: Optional[bool] = None
        if structured_request:
            structured_attempts = 1
            structured_output, parse_error = _validate_structured_reply(reply, req.response_schema)
            structured_first_pass_valid = parse_error is None
            while parse_error is not None and structured_attempts < STRUCTURED_OUTPUT_MAX_ATTEMPTS:
                structured_attempts += 1
                retry_session = SessionState.create(_structured_output_directive(req.response_schema))
                retry_ctx = QueryContext(
                    request_id=_request_id_var.get(),
                    user_id=user_id,
                    tenant_id=ctx.tenant_id,
                    scene=req.scene,
                    max_tokens_budget=req.max_tokens_budget,
                    metadata={"tools_enabled": False, "structured_retry": structured_attempts},
                )
                result = await asyncio.wait_for(
                    _engine_arun_with_session(
                        _structured_retry_prompt(safe_message, parse_error),
                        session=retry_session,
                        ctx=retry_ctx,
                        session_id=session_id,
                        llm_idle_timeout=LLM_IDLE_TIMEOUT_SECONDS,
                    ),
                    timeout=REQUEST_TIMEOUT_SECONDS,
                )
                reply = result.get("content", "")
                structured_output, parse_error = _validate_structured_reply(reply, req.response_schema)
            if parse_error is not None:
                obs_metrics.increment_counter("structured_output_invalid")
                invalid_payload = {
                    "error": "structured_output_invalid",
                    "detail": parse_error,
                    "reply": reply,
                    "session_id": session_id,
                    "stop_reason": result.get("stop_reason"),
                    "tenant_id": ctx.tenant_id,
                    "structured_attempts": structured_attempts,
                    "structured_first_pass_valid": structured_first_pass_valid,
                }
                headers = {"Idempotency-Key": idem_key} if idem_key else None
                response = UTF8JSONResponse(invalid_payload, status_code=422, headers=headers)
                if idem_key and idem_token:
                    await asyncio.to_thread(
                        idempotency_store.finalize, idem_scope, idem_key, idem_token,
                        invalid_payload, response.status_code, "application/json",
                    )
                return response

        payload = {
            "reply": reply,
            "session_id": session_id,
            "stop_reason": result.get("stop_reason"),
            "usage": result.get("usage", {}),
            "model": result.get("model"),
            "tenant_id": ctx.tenant_id,
            "fallback_reason": result.get("fallback_reason"),
        }
        if structured_request:
            payload["structured_output"] = structured_output
            payload["structured_attempts"] = structured_attempts
            payload["structured_first_pass_valid"] = structured_first_pass_valid
        headers = {"Idempotency-Key": idem_key} if idem_key else None
        response = UTF8JSONResponse(payload, headers=headers)
        if idem_key and idem_token:
            finalized = await asyncio.to_thread(
                idempotency_store.finalize,
                idem_scope, idem_key, idem_token,
                payload, response.status_code, "application/json",
            )
            if not finalized:
                logger.warning("idempotency finalize lost lease for key=%s", idem_key)
        return response
    except Exception:
        if idem_claimed:
            release_idempotency()
        raise


@app.post("/api/cancel")
@auth_required
async def cancel_message(request: Request, req: CancelRequest):
    """Cancel the active turn for a session."""
    user_id = (getattr(request.state, "user_id", None)
               or auth_mod.ANONYMOUS_USER_ID)
    if req.session_id:
        info = await asyncio.to_thread(_sqlite_store.get_session_info, req.session_id)
        owner = (info or {}).get("user_id")
        if owner and owner != "anonymous" and owner != user_id:
            raise HTTPException(403, "session does not belong to current user")
    accepted = engine.cancel_active_message(req.session_id)
    return {"ok": accepted, "session_id": req.session_id}


@app.post("/api/steer")
@auth_required
async def steer_message(request: Request, req: SteerRequest):
    """Queue a message into an active turn (next_turn or next_step)."""
    message = _sanitize_message(req.message)
    if not message.strip():
        raise HTTPException(400, "Empty message")
    if req.mode not in {"next_turn", "next_step"}:
        raise HTTPException(400, "mode must be next_turn or next_step")
    user_id = (getattr(request.state, "user_id", None)
               or auth_mod.ANONYMOUS_USER_ID)
    info = await asyncio.to_thread(_sqlite_store.get_session_info, req.session_id)
    owner = (info or {}).get("user_id")
    if owner and owner != "anonymous" and owner != user_id:
        raise HTTPException(403, "session does not belong to current user")
    accepted = engine.enqueue_active_message(req.session_id, message, req.mode)
    if not accepted:
        raise HTTPException(409, "no active turn for this session")
    return {"ok": True, "session_id": req.session_id, "mode": req.mode}


async def _check_redis(redis_url: str) -> Dict[str, Any]:
    """Perform a small Redis PING without adding a Redis client dependency."""
    parsed = urlparse(redis_url)
    if parsed.scheme not in {"redis", "rediss"} or not parsed.hostname:
        return {
            "status": "error",
            "required": True,
            "reason": "REDIS_URL must use redis:// or rediss://",
        }
    if parsed.scheme == "rediss":
        return {
            "status": "error",
            "required": True,
            "reason": "rediss:// is not supported by the lightweight health probe",
        }
    host = parsed.hostname
    port = parsed.port or 6379
    timeout = max(0.1, HEALTH_CHECK_LLM_TIMEOUT)
    started = time.perf_counter()
    writer = None
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=timeout)
        if parsed.password:
            password = parsed.password.encode("utf-8")
            writer.write(b"*2\r\n$4\r\nAUTH\r\n$" + str(len(password)).encode() +
                         b"\r\n" + password + b"\r\n")
            await writer.drain()
            auth_reply = await asyncio.wait_for(reader.readline(), timeout=timeout)
            if not auth_reply.startswith(b"+OK"):
                raise RuntimeError("Redis AUTH failed")
        writer.write(b"*1\r\n$4\r\nPING\r\n")
        await writer.drain()
        reply = await asyncio.wait_for(reader.readline(), timeout=timeout)
        if not reply.startswith(b"+PONG"):
            raise RuntimeError(f"unexpected Redis reply: {reply[:64]!r}")
        return {
            "status": "ok",
            "required": True,
            "reachable": True,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "host": host,
            "port": port,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "error",
            "required": True,
            "reachable": False,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "host": host,
            "port": port,
            "reason": str(exc),
        }
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


async def _check_llm() -> Dict[str, Any]:
    """Check the configured OpenAI-compatible endpoint without making a chat call."""
    result: Dict[str, Any] = {
        "status": "error",
        "required": REQUIRE_LLM_FOR_READINESS,
        "reachable": False,
        "base_url": sync_llm.base_url,
    }
    if httpx is None:
        result["reason"] = "httpx is not installed"
        return result
    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=HEALTH_CHECK_LLM_TIMEOUT) as client:
            response = await client.get(
                f"{sync_llm.base_url}/models",
                headers={"Authorization": f"Bearer {sync_llm.api_key}"},
            )
        result.update({
            "status": "ok" if response.status_code == 200 else "error",
            "reachable": True,
            "status_code": response.status_code,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        })
        if response.status_code != 200:
            result["reason"] = f"LLM /models returned HTTP {response.status_code}"
    except Exception as exc:  # noqa: BLE001
        result.update({
            "reachable": False,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "reason": str(exc),
        })
    return result


def _check_storage() -> Dict[str, Any]:
    """Verify the SQLite database can be opened and its directory is writable."""
    started = time.perf_counter()
    try:
        if DB_PATH == ":memory:":
            parent = Path.cwd()
            conn = sqlite3.connect(":memory:", timeout=2.0)
        else:
            db_file = Path(DB_PATH).expanduser().resolve()
            parent = db_file.parent
            parent.mkdir(parents=True, exist_ok=True)
            if not os.access(parent, os.W_OK):
                raise PermissionError(f"database directory is not writable: {parent}")
            conn = sqlite3.connect(str(db_file), timeout=2.0)
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
        return {
            "status": "ok",
            "required": True,
            "writable": True,
            "path": str(parent),
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "error",
            "required": True,
            "writable": False,
            "path": str(Path(DB_PATH).expanduser().parent) if DB_PATH != ":memory:" else str(Path.cwd()),
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "reason": str(exc),
        }


_health_llm_cache: Dict[str, Any] = {
    "status": "unknown",
    "required": REQUIRE_LLM_FOR_READINESS,
    "reachable": False,
    "base_url": sync_llm.base_url,
    "reason": "LLM health probe has not completed yet",
    "checked_at": None,
}
_health_llm_lock = asyncio.Lock()


async def _refresh_health_llm_cache(force: bool = False) -> Dict[str, Any]:
    """Refresh the LLM health snapshot without making normal health requests wait."""
    now = time.monotonic()
    checked_at = _health_llm_cache.get("checked_monotonic")
    if not force and checked_at is not None and now - checked_at < HEALTH_CACHE_TTL_SECONDS:
        return dict(_health_llm_cache)
    async with _health_llm_lock:
        checked_at = _health_llm_cache.get("checked_monotonic")
        if not force and checked_at is not None and now - checked_at < HEALTH_CACHE_TTL_SECONDS:
            return dict(_health_llm_cache)
        result = await _check_llm()
        result["checked_at"] = time.time()
        result["checked_monotonic"] = time.monotonic()
        _health_llm_cache.clear()
        _health_llm_cache.update(result)
        return dict(_health_llm_cache)


async def _health_llm_refresh_loop(stop: asyncio.Event) -> None:
    """Keep detailed health diagnostics fresh in the background."""
    while not stop.is_set():
        try:
            await _refresh_health_llm_cache(force=True)
        except asyncio.CancelledError:
            break
        except Exception as exc:  # noqa: BLE001
            logger.warning("health LLM refresh failed: %s", exc)
        try:
            await asyncio.wait_for(stop.wait(), timeout=HEALTH_REFRESH_INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            continue


async def _dependency_checks(include_llm: bool = True, *, cached_llm: bool = False) -> Dict[str, Dict[str, Any]]:
    checks: Dict[str, Dict[str, Any]] = {
        "storage": await asyncio.to_thread(_check_storage),
        "config": {
            "status": "ok" if ConfigValidator.validate() else "error",
            "required": True,
        },
    }
    if include_llm:
        checks["llm"] = (dict(_health_llm_cache) if cached_llm
                         else await _refresh_health_llm_cache(force=True))
    redis_url = (os.environ.get("REDIS_URL") or "").strip()
    if redis_url:
        checks["redis"] = await _check_redis(redis_url)
    else:
        checks["redis"] = {
            "status": "skipped",
            "required": False,
            "reason": "REDIS_URL not configured",
        }
    if a2a_hub is None:
        checks["a2a"] = {
            "status": "skipped",
            "required": False,
            "reason": "A2A hub not initialized",
        }
    else:
        checks["a2a"] = await asyncio.to_thread(a2a_hub.health)
    return checks


def _checks_are_ready(checks: Dict[str, Dict[str, Any]]) -> bool:
    return all(
        check.get("status") == "ok"
        for check in checks.values()
        if check.get("required", True)
    )


@app.get("/healthz")
async def healthz():
    """Liveness: process is alive; do not probe dependencies here."""
    return {"ok": True, "uptime_seconds": int(time.time() - _PROCESS_START)}


@app.get("/api/ready")
async def readiness():
    """Readiness: required local and external dependencies are available."""
    checks = await _dependency_checks(include_llm=True)
    ready = _checks_are_ready(checks)
    return JSONResponse(
        status_code=200 if ready else 503,
        content={
            "ready": ready,
            "timestamp": time.time(),
            "checks": checks,
            "failing_check": next(
                (name for name, check in checks.items()
                 if check.get("status") == "error" and check.get("required", True)),
                None,
            ),
        },
    )


@app.get("/api/health")
async def health():
    """Fast detailed diagnostics using the background-refreshed LLM snapshot."""
    checks = await _dependency_checks(include_llm=True, cached_llm=True)
    process_ok = True
    dependencies_ok = all(
        check.get("status") == "ok"
        or not check.get("required", True)
        for check in checks.values()
    )
    result: Dict[str, Any] = {
        "ok": bool(process_ok and dependencies_ok),
        "process_ok": process_ok,
        "agent": "SimpleAgent",
        "version": "2.1.0",
        "uptime_seconds": int(time.time() - _PROCESS_START),
        "timestamp": time.time(),
        "checks": checks,
        "sessions": session_manager.stats(),
        "requests": dict(_request_counter),
        "inflight": _inflight.count,
        "tool_resilience": {
            "circuits": engine.tool_resilience_snapshot(),
            "policy": {
                "max_retries": engine.tool_max_retries,
                "retry_base_seconds": engine.tool_retry_base_seconds,
                "timeout_seconds": engine.tool_timeout_seconds,
            },
        },
        "runtime_retention": {
            "policy": _runtime_retention_policy(),
            "stores": await asyncio.to_thread(_runtime_retention_stats),
        },
    }
    if psutil is not None:
        try:
            mem = psutil.virtual_memory()
            disk = psutil.disk_usage(str(Path(DB_PATH).resolve().parent if DB_PATH != ":memory:" else Path.cwd()))
            result["system"] = {
                "cpu_percent": psutil.cpu_percent(interval=None),
                "memory_total_gb": round(mem.total / (1024 ** 3), 1),
                "memory_used_gb": round(mem.used / (1024 ** 3), 1),
                "memory_percent": mem.percent,
                "disk_total_gb": round(disk.total / (1024 ** 3), 1),
                "disk_used_gb": round(disk.used / (1024 ** 3), 1),
                "disk_percent": disk.percent,
            }
        except Exception as exc:  # noqa: BLE001
            result["system"] = {"error": str(exc)}
    else:
        result["system"] = {"note": "psutil not installed"}
    result["llm"] = {
        **checks["llm"],
        "base_url": sync_llm.base_url,
        "model": sync_llm.model,
    }
    result["a2a"] = a2a_hub.stats() if a2a_hub is not None else {
        "ready": False,
        "error": "not initialized",
    }
    return result


@app.get("/api/metrics")
async def metrics_endpoint():
    """合法 Prometheus 文本 (内置实现; # TYPE 行不含 label)。"""
    lines = [
        "# HELP agent_uptime_seconds Process uptime in seconds",
        "# TYPE agent_uptime_seconds gauge",
        f"agent_uptime_seconds {int(time.time() - _PROCESS_START)}",
        "# HELP agent_requests_total Total API requests",
        "# TYPE agent_requests_total counter",
        f'agent_requests_total{{status="success"}} '
        f'{_request_counter["total"] - _request_counter["errors"]}',
        f'agent_requests_total{{status="error"}} {_request_counter["errors"]}',
        "# HELP agent_active_sessions In-memory session count",
        "# TYPE agent_active_sessions gauge",
        f"agent_active_sessions {session_manager.active_count}",
    ]
    # Export host-level gauges when psutil is available.  Metrics must remain
    # best-effort: a missing optional dependency or an unreadable mount must
    # never make the scrape endpoint fail.
    if psutil is not None:
        try:
            memory = psutil.virtual_memory()
            lines.extend([
                "# HELP system_memory_usage_percent System memory usage percentage",
                "# TYPE system_memory_usage_percent gauge",
                f"system_memory_usage_percent {float(memory.percent):.3f}",
            ])
        except Exception:  # noqa: BLE001
            pass
        try:
            lines.extend([
                "# HELP system_cpu_usage_percent System CPU usage percentage",
                "# TYPE system_cpu_usage_percent gauge",
                f"system_cpu_usage_percent {float(psutil.cpu_percent(interval=None)):.3f}",
            ])
        except Exception:  # noqa: BLE001
            pass
        try:
            disk_path = (
                Path(DB_PATH).resolve().parent
                if DB_PATH != ":memory:"
                else Path.cwd()
            )
            disk = psutil.disk_usage(str(disk_path))
            lines.extend([
                "# HELP system_disk_usage_percent Disk usage percentage for the agent storage volume",
                "# TYPE system_disk_usage_percent gauge",
                f"system_disk_usage_percent {float(disk.percent):.3f}",
            ])
        except Exception:  # noqa: BLE001
            pass

    if a2a_hub is not None:
        a2a_stats = a2a_hub.stats()
        counters = a2a_stats.get("counters", {})
        local_stats = a2a_stats.get("local", {})
        persisted = local_stats.get("persisted", {}) or {}
        lines.extend([
            "# HELP a2a_tasks_total Total A2A tasks submitted",
            "# TYPE a2a_tasks_total counter",
            f'a2a_tasks_total{{agent="local"}} {counters.get("submitted", 0)}',
            f'a2a_tasks_total{{state="completed"}} {counters.get("completed", 0)}',
            f'a2a_tasks_total{{state="failed"}} {counters.get("failed", 0)}',
            f'a2a_tasks_total{{state="timed_out"}} {counters.get("timed_out", 0)}',
            f'a2a_tasks_total{{state="cancelled"}} {counters.get("cancelled", 0)}',
            "# HELP a2a_tasks_persisted Persisted A2A task count by state",
            "# TYPE a2a_tasks_persisted gauge",
        ])
        for state, count in persisted.items():
            lines.append(f'a2a_tasks_persisted{{state="{state}"}} {count}')

    obs_text = obs_metrics.get_prometheus_text()
    if obs_text:
        lines.append(obs_text)
    return PlainTextResponse("\n".join(lines) + "\n",
                             media_type="text/plain; version=0.0.4")


@app.get("/api/observability")
async def observability_dashboard():
    return obs_metrics.get_metrics()


@app.get("/api/runtime/retention")
@auth_required
async def runtime_retention_status(request: Request):
    """Operational retention policy and current bounded-storage footprint."""
    return {
        "policy": _runtime_retention_policy(),
        "stores": await asyncio.to_thread(_runtime_retention_stats),
    }


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    """Avoid turning the browser's optional favicon request into an app error."""
    return Response(status_code=204)


@app.get("/dashboard")
async def dashboard_page():
    """可观测面板(自包含 HTML,轮询 /api/health /api/costs /api/tools /api/metrics)。"""
    from fastapi.responses import FileResponse
    page = web_dir / "dashboard.html"
    if page.exists():
        return FileResponse(str(page), media_type="text/html")
    raise HTTPException(status_code=404, detail="dashboard.html not found")


# ── 工具 / 会话 / 记忆端点 ────────────────────────────────────
@app.get("/api/tools")
async def list_tools():
    tools = []
    for name, tool in tool_registry.tools.items():
        tools.append({
            "name": name,
            "description": getattr(tool, "description", "") or "",
            "permission_level": getattr(tool, "permission_level", "allow"),
            "resilience": engine.tool_resilience_snapshot().get(
                name, {"state": "closed", "consecutive_failures": 0}),
        })
    return {"tools": tools, "policy": {
        "max_retries": engine.tool_max_retries,
        "timeout_seconds": engine.tool_timeout_seconds,
    }}


def _read_facts(limit: int) -> List[Dict[str, Any]]:
    """facts.json 读取 (原 /api/conversations 与 /api/analytics 重复代码合并)。"""
    facts_path = Path("memory/facts.json")
    if not facts_path.exists():
        return []
    try:
        facts = json.loads(facts_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    if not isinstance(facts, list):
        return []
    return [
        {
            "session_id": item.get("session_id", "unknown"),
            "fact": str(item.get("fact", ""))[:100],
            "created_at": item.get("created_at", ""),
        }
        for item in facts[-limit:]
    ]


@app.get("/api/conversations")
@auth_required
async def list_conversations(request: Request, limit: int = 20):
    """List recent conversation sessions (SQLite store first, facts.json fallback)."""
    try:
        sessions = await asyncio.to_thread(_sqlite_store.list_sessions, limit)
        results = [{
            "session_id": s.get("id", "unknown"),
            "message_count": s.get("message_count", 0),
            "created_at": s.get("created_at", ""),
            "updated_at": s.get("updated_at", ""),
        } for s in sessions]
        if not results:
            results = _read_facts(limit)
        return {"conversations": results, "total": len(results), "limit": limit}
    except Exception as e:  # noqa: BLE001
        return {"error": str(e), "conversations": []}


@app.delete("/api/conversations/{session_id}")
@auth_required
async def delete_conversation(request: Request, session_id: str):
    try:
        session_manager.drop(session_id, persist=False)
        deleted = await asyncio.to_thread(_sqlite_store.delete_session, session_id)
        return {"deleted": deleted, "session_id": session_id}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, str(e))


@app.get("/api/analytics")
async def analytics(limit: int = 50):
    try:
        stats = await asyncio.to_thread(_sqlite_store.get_stats)
        sessions = await asyncio.to_thread(_sqlite_store.list_sessions, limit)
        results = [{
            "session_id": s.get("id", "unknown"),
            "message_count": s.get("message_count", 0),
            "created_at": s.get("created_at", ""),
        } for s in sessions]
        if not results:
            results = _read_facts(limit)
        return {
            "total_sessions": stats.get("total_sessions", 0),
            "total_messages": stats.get("total_messages", 0),
            "avg_messages_per_session": stats.get("average_messages_per_session", 0),
            "sessions": results,
        }
    except Exception as e:  # noqa: BLE001
        return {"error": str(e), "total_sessions": 0, "total_messages": 0}


# ── SQLite 端点 (全局单例, 不再每请求开关连接) ─────────────────
@app.get("/api/sqlite/sessions")
async def sqlite_list_sessions(limit: int = 20):
    try:
        sessions = await asyncio.to_thread(_sqlite_store.list_sessions, limit)
        return {"sessions": sessions, "count": len(sessions)}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, str(e))


@app.get("/api/sqlite/session/{session_id}")
async def sqlite_get_session(session_id: str):
    try:
        return await asyncio.to_thread(_sqlite_store.export_session, session_id)
    except ValueError:
        raise HTTPException(404, f"Session {session_id} not found")
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, str(e))


@app.get("/api/sqlite/search")
async def sqlite_search_messages(query: str, limit: int = 20):
    try:
        results = await asyncio.to_thread(_sqlite_store.search_messages, query, limit)
        return {"results": results, "count": len(results)}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, str(e))


@app.get("/api/sqlite/stats")
async def sqlite_stats():
    try:
        return await asyncio.to_thread(_sqlite_store.get_stats)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, str(e))


# ── 成本 ─────────────────────────────────────────────────────
@app.get("/api/costs")
async def costs_summary():
    summary = cost_tracker.get_summary(group_by="model")
    return {
        "price_version": cost_tracker.price_version,
        "total_cost": summary.total_cost,
        "total_tokens": summary.total_tokens,
        "request_count": summary.request_count,
        "by_model": summary.by_model,
        "currency": summary.currency,
    }


@app.get("/api/budgets")
async def budgets_overview():
    """只读: 各租户的 token 预算 (gateway) 与成本预算 (cost_tracker) 及告警状态。

    未配置任何预算时返回 enabled=false 的空视图 (端点始终存在, 便于面板固定接线)。
    """
    token_budgets = (model_gateway.budget_snapshot()
                     if model_gateway is not None else {})
    tenants = sorted(set(token_budgets) | set(cost_tracker.tenant_budgets))

    now = time.time()
    month_ago = now - 30 * 24 * 3600
    rows: List[Dict[str, Any]] = []
    for tid in tenants:
        cost_info = await asyncio.to_thread(
            cost_tracker.get_tenant_costs, tid, month_ago, now)
        rows.append({
            "tenant_id": tid,
            "tokens": token_budgets.get(tid),
            "cost": cost_info.get("budget"),
            "cost_used_usd": cost_info.get("cost", 0.0),
            "requests": cost_info.get("requests", 0),
            "alert": cost_info.get("alert"),
        })

    alerts = await asyncio.to_thread(_check_tenant_budget_alerts)
    return {
        "enabled": bool(token_budgets or cost_tracker.tenant_budgets),
        "policy": BUDGET_POLICY.value,
        "routing_enabled": model_router is not None,
        "gateway_enabled": model_gateway is not None,
        "alert_threshold": BUDGET_ALERT_THRESHOLD,
        "tenants": rows,
        "alerts": alerts,
        "currency": "USD",
    }


@app.get("/api/routing")
async def routing_overview():
    """只读: 当前生效的路由规则与模型路由表 (演示/排障用)。"""
    return {
        "routing_enabled": model_router is not None,
        "default_model": getattr(model_router, "default_model", None),
        "rules": model_router.get_rule_summary() if model_router else [],
        "routes": [
            {
                "name": r.name, "provider": r.provider, "priority": r.priority,
                "context_window": r.context_window, "healthy": r.is_healthy,
                "cost_per_1m_input": r.cost_per_1m_input,
                "cost_per_1m_output": r.cost_per_1m_output,
            }
            for r in (model_gateway.get_available_routes() if model_gateway else [])
        ],
    }


# ── 安全 / 情感 / 摘要 ────────────────────────────────────────
@app.post("/api/security/scan")
async def security_scan(req: SecurityRequest):
    if not req.text.strip():
        raise HTTPException(400, "Empty text")
    pii_result = pii_redact(req.text)
    has_pii = len(pii_result.found_pii) > 0
    scan_result = prompt_scan(req.text)
    return {
        "is_safe": not has_pii and scan_result.is_safe,
        "pii": {
            "detected": has_pii,
            "count": len(pii_result.found_pii),
            "types": list(set(f.pii_type for f in pii_result.found_pii)),
            "redacted_text": pii_result.redacted_text,
        },
        "injection": {
            "detected": not scan_result.is_safe,
            "threats": scan_result.threats,
            "cleaned_text": scan_result.cleaned,
        },
    }


@app.post("/api/sentiment")
async def sentiment(req: SentimentRequest):
    # 简单客服场景默认关闭情绪识别；确需启用时显式设置
    # SIMPLE_AGENT_ENABLE_SENTIMENT=1，避免前端/外部请求无意间触发。
    enabled = os.getenv("SIMPLE_AGENT_ENABLE_SENTIMENT", "0").strip().lower() in {
        "1", "true", "yes", "on",
    }
    if not enabled or sentiment_analyze is None:
        raise HTTPException(404, "sentiment analysis disabled")
    if not req.text.strip():
        raise HTTPException(400, "Empty text")
    return sentiment_analyze(req.text, session_id=req.session_id)


@app.post("/api/summary")
async def summary(req: SummaryRequest):
    if conversation_summary is None:
        raise HTTPException(501, "summary module not available")
    if not req.messages:
        raise HTTPException(400, "Empty messages")
    return conversation_summary(req.messages, llm_client=sync_llm)


@app.get("/api/card")
async def agent_card():
    return {
        "name": "SimpleAgent",
        "description": "Production-hardened AI agent (P6)",
        "version": "2.1.0",
        "capabilities": ["chat", "streaming", "tool_use", "memory",
                         "session_isolation", "cost_tracking"],
        "tools": list(tool_registry.tools.keys()),
        "supported_protocols": ["http", "sse", "a2a"],
    }


@app.post("/api/voice/transcribe")
@auth_required
async def voice_transcribe(request: Request, sample_rate: int = 16000):
    """Transcribe mono PCM16 audio captured via Web Audio into text.

    Uses server-side SiliconFlow SenseVoiceSmall ASR instead of Chrome's Web
    Speech API (which depends on unreachable Google servers). Never returns
    fabricated transcripts on failure.
    """
    from my_agent import asr as voice_asr

    body = await request.body()
    if len(body) > voice_asr.MAX_PCM_BYTES * 2:
        raise HTTPException(status_code=413, detail="音频数据过大，单次请控制在 60 秒内")
    try:
        result = await voice_asr.transcribe_pcm16(body, sample_rate=sample_rate)
    except voice_asr.VoiceASRError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return {
        "ok": True,
        "text": result["text"],
        "duration_ms": result["duration_ms"],
        "provider": result["provider"],
    }


# Static files mounted AFTER API routes
app.mount("/", StaticFiles(directory=str(web_dir), html=True), name="web")


if __name__ == "__main__":
    import uvicorn
    workers = int(os.environ.get("WORKERS", "1"))
    print(f"SimpleAgent v2.1 (Production) — http://localhost:8000 (workers={workers})")
    # import string 形式支持 workers > 1 (文件名 app_prod 不含点,可作模块名)
    uvicorn.run("app_prod:app", host="0.0.0.0", port=8000, workers=workers)

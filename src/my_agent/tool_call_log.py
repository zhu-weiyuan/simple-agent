# -*- coding: utf-8 -*-
"""
my_agent.tool_call_log — 工具调用审计落库（SA-01）

仿 cost_tracker 的内存缓冲 + 周期/关停 flush 模式：工具执行完成后先写入内存
缓冲区，flush_to_sqlite() 批量 INSERT OR IGNORE 落 tool_calls 表，
靠 UNIQUE(session_id, idempotency_key) 去重。落库失败只记日志，绝不影响对话主链路。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_MAX_RESULT_CHARS = 8000

_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS tool_calls (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    message_id INTEGER,
    tool_name TEXT NOT NULL,
    arguments_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT,
    status TEXT NOT NULL CHECK(status IN ('pending','running','succeeded','failed','cancelled')),
    error_message TEXT,
    idempotency_key TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0 CHECK(retry_count >= 0),
    started_at TEXT,
    finished_at TEXT,
    duration_ms INTEGER CHECK(duration_ms IS NULL OR duration_ms >= 0),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(session_id, idempotency_key)
)
"""


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


class ToolCallRecorder:
    """内存缓冲的工具调用审计记录器，flush 时批量写 tool_calls。"""

    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self._buffer: List[Dict[str, Any]] = []

    # ── 记录 ──────────────────────────────────────────────
    def record(
        self,
        *,
        session_id: str,
        tool_name: str,
        arguments: Any,
        result: Any,
        is_error: bool,
        idempotency_key: Optional[str],
        started_at: float,
        finished_at: float,
        error_message: Optional[str] = None,
        retry_count: int = 0,
    ) -> None:
        """缓冲一条工具调用记录。任何异常都不外抛。"""
        try:
            duration_ms = max(0, int(round((finished_at - started_at) * 1000)))
            if isinstance(arguments, (dict, list)):
                arguments_json = json.dumps(arguments, ensure_ascii=False)
            else:
                arguments_json = json.dumps(arguments, ensure_ascii=False) if arguments is not None else "{}"
            try:
                result_json = json.dumps(result, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                result_json = str(result)
            if result_json and len(result_json) > _MAX_RESULT_CHARS:
                result_json = result_json[:_MAX_RESULT_CHARS] + "…<truncated>"

            row = {
                "id": uuid.uuid4().hex,
                "session_id": session_id or "default",
                "message_id": None,
                "tool_name": tool_name,
                "arguments_json": arguments_json,
                "result_json": result_json,
                "status": "failed" if is_error else "succeeded",
                "error_message": error_message,
                "idempotency_key": idempotency_key,
                "retry_count": max(0, int(retry_count)),
                "started_at": _iso(started_at),
                "finished_at": _iso(finished_at),
                "duration_ms": duration_ms,
            }
            with self._lock:
                self._buffer.append(row)
        except Exception as exc:  # noqa: BLE001
            logger.warning("tool_call_log record failed: %s", exc)

    # ── 落库 ──────────────────────────────────────────────
    def flush_to_sqlite(self) -> int:
        """把缓冲记录批量 INSERT OR IGNORE 落库，返回本次写入条数（去重后）。"""
        if not self.db_path:
            return 0
        with self._lock:
            snapshot = list(self._buffer)
            self._buffer.clear()
        if not snapshot:
            return 0
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(self.db_path)
            conn.execute(_CREATE_TABLE_SQL)
            conn.executemany(
                """INSERT OR IGNORE INTO tool_calls
                   (id, session_id, message_id, tool_name, arguments_json, result_json,
                    status, error_message, idempotency_key, retry_count,
                    started_at, finished_at, duration_ms)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                [
                    (
                        r["id"], r["session_id"], r["message_id"], r["tool_name"],
                        r["arguments_json"], r["result_json"], r["status"],
                        r["error_message"], r["idempotency_key"], r["retry_count"],
                        r["started_at"], r["finished_at"], r["duration_ms"],
                    )
                    for r in snapshot
                ],
            )
            conn.commit()
            return len(snapshot)
        except Exception as exc:  # noqa: BLE001
            # 落库失败把记录放回缓冲，下次 flush 重试，不影响主链路
            logger.warning("tool_call_log flush failed, keeping %d records: %s", len(snapshot), exc)
            with self._lock:
                self._buffer.extend(snapshot)
            return 0
        finally:
            if conn is not None:
                conn.close()

    def pending_count(self) -> int:
        with self._lock:
            return len(self._buffer)

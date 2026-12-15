# -*- coding: utf-8 -*-
"""SA-01: ToolCallRecorder 缓冲/落库/去重/状态字段单测。

用临时文件 SQLite（recorder 每次 flush 新建连接，:memory: 无法跨连接保留），
模拟引擎/DSH 工具执行完成后的 record() 调用。
"""
import json
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def _rows(db_path: str):
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(
            "SELECT session_id, tool_name, arguments_json, result_json, status,"
            " error_message, idempotency_key, duration_ms, started_at, finished_at"
            " FROM tool_calls ORDER BY rowid"
        )
        return cur.fetchall()
    finally:
        conn.close()


def test_record_succeeded_call_flushes_with_status_and_duration():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = str(Path(tmp) / "audit.db")
        from my_agent.tool_call_log import ToolCallRecorder

        rec = ToolCallRecorder(db_path=db_path)
        t0 = time.time()
        time.sleep(0.01)
        t1 = time.time()
        rec.record(
            session_id="s-1",
            tool_name="calculator",
            arguments={"expression": "1+1"},
            result="2",
            is_error=False,
            idempotency_key="calculator:{\"expression\":\"1+1\"}",
            started_at=t0,
            finished_at=t1,
        )
        written = rec.flush_to_sqlite()
        assert written == 1

        rows = _rows(db_path)
        assert len(rows) == 1
        session_id, tool_name, args_json, result_json, status, err, key, dur, started, finished = rows[0]
        assert session_id == "s-1"
        assert tool_name == "calculator"
        assert json.loads(args_json) == {"expression": "1+1"}
        assert json.loads(result_json) == "2"
        assert status == "succeeded"
        assert err is None
        assert key == "calculator:{\"expression\":\"1+1\"}"
        # duration_ms 为正整数，时间戳齐备
        assert isinstance(dur, int) and dur >= 10
        assert started and finished


def test_failed_call_records_failed_status_and_error_message():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = str(Path(tmp) / "audit.db")
        from my_agent.tool_call_log import ToolCallRecorder

        rec = ToolCallRecorder(db_path=db_path)
        t0, t1 = time.time(), time.time() + 0.05
        rec.record(
            session_id="s-2",
            tool_name="read_file",
            arguments={"path": "/missing.txt"},
            result="错误: file not found",
            is_error=True,
            idempotency_key="read_file:{\"path\":\"/missing.txt\"}",
            started_at=t0,
            finished_at=t1,
            error_message="错误: file not found",
        )
        rec.flush_to_sqlite()

        rows = _rows(db_path)
        assert len(rows) == 1
        _, _, _, _, status, err, _, dur, _, _ = rows[0]
        assert status == "failed"
        assert err == "错误: file not found"
        assert isinstance(dur, int) and dur >= 0


def test_duplicate_idempotency_key_is_ignored():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = str(Path(tmp) / "audit.db")
        from my_agent.tool_call_log import ToolCallRecorder

        rec = ToolCallRecorder(db_path=db_path)
        key = "calculator:{\"expression\":\"2*3\"}"
        # 同一指纹连续记录两次（重试/重复派发）
        for _ in range(2):
            rec.record(
                session_id="s-3",
                tool_name="calculator",
                arguments={"expression": "2*3"},
                result="6",
                is_error=False,
                idempotency_key=key,
                started_at=time.time(),
                finished_at=time.time(),
            )
        rec.flush_to_sqlite()
        rows = _rows(db_path)
        assert len(rows) == 1, "UNIQUE(session_id,idempotency_key) + INSERT OR IGNORE 应去重"


def test_empty_buffer_flush_returns_zero():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = str(Path(tmp) / "audit.db")
        from my_agent.tool_call_log import ToolCallRecorder

        rec = ToolCallRecorder(db_path=db_path)
        assert rec.flush_to_sqlite() == 0
        assert rec.pending_count() == 0


def test_flush_failure_does_not_raise_and_keeps_buffer():
    from my_agent.tool_call_log import ToolCallRecorder

    rec = ToolCallRecorder(db_path="/nonexistent-dir/audit.db")
    rec.record(
        session_id="s-4",
        tool_name="calculator",
        arguments={},
        result="ok",
        is_error=False,
        idempotency_key="k1",
        started_at=time.time(),
        finished_at=time.time(),
    )
    # 目录不存在导致连接失败，不外抛且记录保留待重试
    assert rec.flush_to_sqlite() == 0
    assert rec.pending_count() == 1

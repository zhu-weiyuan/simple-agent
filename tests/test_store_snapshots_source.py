# -*- coding: utf-8 -*-
"""SA-03: session_snapshots 为唯一真相源，stats/export/search 读快照而非 messages 表。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def _store():
    from my_agent.memory.sqlite_store import SqliteConversationStore
    return SqliteConversationStore(":memory:")


def test_stats_counts_snapshots_not_messages_table():
    store = _store()
    try:
        store.create_session("s-1", "Alpha")
        store.create_session("s-2", "Beta")
        store.replace_session_messages("s-1", [
            {"role": "user", "content": "第一个问题"},
            {"role": "assistant", "content": "第一个回答"},
        ])
        store.replace_session_messages("s-2", [
            {"role": "user", "content": "第二个问题"},
        ])
        stats = store.get_stats()
        assert stats["total_sessions"] == 2
        # 3 条快照，与 messages 表无关
        assert stats["total_messages"] == 3
    finally:
        store.close()


def test_export_reads_snapshots():
    store = _store()
    try:
        store.create_session("exp-1", "导出标题")
        store.replace_session_messages("exp-1", [
            {"role": "user", "content": "问 A"},
            {"role": "assistant", "content": "答 A", "metadata": {"k": "v"}},
        ])
        exported = store.export_session("exp-1")
        assert exported["title"] == "导出标题"
        assert exported["message_count"] == 2
        assert [m["content"] for m in exported["messages"]] == ["问 A", "答 A"]
        assert exported["messages"][1]["metadata"] == {"k": "v"}
    finally:
        store.close()


def test_search_reads_snapshots_with_session_title():
    store = _store()
    try:
        store.create_session("srch-1", "搜索标题")
        store.replace_session_messages("srch-1", [
            {"role": "user", "content": "如何用 SQLite 做索引"},
            {"role": "assistant", "content": "索引通过 B+ 树加速"},
        ])
        results = store.search_messages("SQLite")
        assert len(results) == 1
        assert results[0]["session_id"] == "srch-1"
        assert results[0]["session_title"] == "搜索标题"
        assert results[0]["role"] == "user"
    finally:
        store.close()


def test_empty_messages_table_does_not_affect_reads():
    """messages 表为空（legacy 未写）时，stats/export/search 仍以快照为准。"""
    store = _store()
    try:
        store.create_session("iso-1", "隔离")
        store.replace_session_messages("iso-1", [
            {"role": "user", "content": "只在快照里的内容"},
        ])
        # 显式确认 messages 表为空
        with store._get_conn() as conn:
            count = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        assert count == 0

        assert store.get_stats()["total_messages"] == 1
        assert store.export_session("iso-1")["message_count"] == 1
        assert len(store.search_messages("快照里的内容")) == 1
    finally:
        store.close()

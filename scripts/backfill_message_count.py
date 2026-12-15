# -*- coding: utf-8 -*-
"""一次性回填脚本：按 session_snapshots 行数修正 sessions.message_count。

背景（SA-03）：生产持久化以 session_snapshots 为唯一真相源，message_count 应
等于该会话快照行数。历史版本遗留了 50 个 count > 快照数的漂移行。本脚本只更新
sessions.message_count，不动其他表；对仍存在于 legacy messages 表的 14 个会话
保持原样（不在本次回填范围）。

用法：
    python scripts/backfill_message_count.py            # 实写
    python scripts/backfill_message_count.py --dry-run  # 只打印不写
    python scripts/backfill_message_count.py path/to/conversations.db
"""
import argparse
import sqlite3
from pathlib import Path

DEFAULT_DB = Path(__file__).resolve().parent.parent / "conversations.db"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("db", nargs="?", default=str(DEFAULT_DB))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    try:
        # 目标集合：无 messages 表遗留行、且 count 与快照数不一致的会话
        rows = conn.execute(
            """
            SELECT s.id, s.message_count,
                   (SELECT COUNT(*) FROM session_snapshots n
                     WHERE n.session_id = s.id) AS snap_count
              FROM sessions s
             WHERE NOT EXISTS (SELECT 1 FROM messages m WHERE m.session_id = s.id)
               AND s.message_count <> (
                   SELECT COUNT(*) FROM session_snapshots n
                    WHERE n.session_id = s.id)
            """
        ).fetchall()

        before_sum = conn.execute("SELECT COALESCE(SUM(message_count),0) FROM sessions").fetchone()[0]
        print(f"[before] 目标漂移会话 {len(rows)} 个；全库 SUM(message_count)={before_sum}")
        for r in rows:
            print(f"  {r['id']}: count={r['message_count']} -> snap={r['snap_count']}")

        if args.dry_run:
            print("[dry-run] 未写入。")
            return

        updated = 0
        for r in rows:
            conn.execute(
                "UPDATE sessions SET message_count = ?, updated_at = datetime('now') WHERE id = ?",
                (r["snap_count"], r["id"]),
            )
            updated += 1
        conn.commit()

        after_sum = conn.execute("SELECT COALESCE(SUM(message_count),0) FROM sessions").fetchone()[0]
        remaining = conn.execute(
            """
            SELECT COUNT(*) FROM sessions s
             WHERE NOT EXISTS (SELECT 1 FROM messages m WHERE m.session_id = s.id)
               AND s.message_count <> (
                   SELECT COUNT(*) FROM session_snapshots n WHERE n.session_id = s.id)
            """
        ).fetchone()[0]
        print(f"[after] 更新 {updated} 行；全库 SUM(message_count)={after_sum}；"
              f"目标集合剩余漂移 {remaining} 个")
    finally:
        conn.close()


if __name__ == "__main__":
    main()

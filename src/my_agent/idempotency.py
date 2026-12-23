# -*- coding: utf-8 -*-
"""Durable request idempotency records.

Two interchangeable backends are provided:

- ``RedisIdempotencyStore``: Redis Hash + Lua scripts.  All state transitions
  (claim / finalize / release) are atomic across threads and worker processes;
  pending leases and completed responses are both bounded by Redis TTLs.
- ``IdempotencyStore``: SQLite fallback kept for local development and tests.

Both stores intentionally keep only a request fingerprint and the final
response; raw user messages are never written to the store.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class IdempotencyResult:
    status: str  # claimed, replay, conflict, in_progress
    token: Optional[str] = None
    status_code: int = 200
    content_type: str = "application/json"
    response_body: Optional[str] = None


class IdempotencyStore:
    """SQLite-backed idempotency key store.

    ``scope`` should contain the authenticated tenant and user.  A pending
    claim is leased so a process killed mid-request cannot block a key forever.
    """

    def __init__(self, db_path: str, pending_ttl_seconds: float = 300.0) -> None:
        self.db_path_str = db_path
        self.pending_ttl_seconds = max(1.0, float(pending_ttl_seconds))
        self.db_path = Path(db_path) if db_path != ":memory:" else None
        self._persistent_conn: Optional[sqlite3.Connection] = None
        if db_path == ":memory:":
            self._persistent_conn = self._connect()
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path_str, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _conn(self) -> sqlite3.Connection:
        return self._persistent_conn or self._connect()

    def _ensure_schema(self) -> None:
        if self.db_path is not None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS idempotency_records (
                    scope TEXT NOT NULL,
                    key TEXT NOT NULL,
                    request_hash TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('pending', 'completed')),
                    status_code INTEGER NOT NULL DEFAULT 200,
                    content_type TEXT NOT NULL DEFAULT 'application/json',
                    response_body TEXT,
                    owner_token TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (scope, key)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_idempotency_updated "
                "ON idempotency_records(updated_at)"
            )
            conn.commit()

    @staticmethod
    def fingerprint(payload: Any) -> str:
        """Return a stable SHA-256 fingerprint without retaining the payload."""
        encoded = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            default=str,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def claim(self, scope: str, key: str, request_hash: str) -> IdempotencyResult:
        now = time.time()
        token = secrets.token_urlsafe(24)
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM idempotency_records WHERE scope=? AND key=?",
                (scope, key),
            ).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO idempotency_records
                    (scope, key, request_hash, status, owner_token, created_at, updated_at)
                    VALUES (?, ?, ?, 'pending', ?, ?, ?)
                    """,
                    (scope, key, request_hash, token, now, now),
                )
                conn.commit()
                return IdempotencyResult(status="claimed", token=token)

            if row["request_hash"] != request_hash:
                conn.commit()
                return IdempotencyResult(status="conflict")

            if row["status"] == "completed":
                conn.commit()
                return IdempotencyResult(
                    status="replay",
                    status_code=int(row["status_code"]),
                    content_type=row["content_type"],
                    response_body=row["response_body"] or "",
                )

            # Reclaim an abandoned lease, but make finalize/release token-bound
            # so an old worker cannot overwrite the newer request's response.
            if now - float(row["updated_at"]) > self.pending_ttl_seconds:
                conn.execute(
                    "UPDATE idempotency_records SET owner_token=?, updated_at=? "
                    "WHERE scope=? AND key=? AND status='pending'",
                    (token, now, scope, key),
                )
                conn.commit()
                return IdempotencyResult(status="claimed", token=token)

            conn.commit()
            return IdempotencyResult(status="in_progress")
        except Exception:
            conn.rollback()
            raise
        finally:
            if self._persistent_conn is None:
                conn.close()

    def finalize(
        self,
        scope: str,
        key: str,
        token: str,
        response: Any,
        status_code: int = 200,
        content_type: str = "application/json",
    ) -> bool:
        body = response if isinstance(response, str) else json.dumps(
            response, ensure_ascii=False, separators=(",", ":"), default=str
        )
        conn = self._conn()
        try:
            cur = conn.execute(
                """
                UPDATE idempotency_records
                   SET status='completed', status_code=?, content_type=?,
                       response_body=?, owner_token=NULL, updated_at=?
                 WHERE scope=? AND key=? AND status='pending' AND owner_token=?
                """,
                (int(status_code), content_type, body, time.time(), scope, key, token),
            )
            conn.commit()
            return cur.rowcount == 1
        finally:
            if self._persistent_conn is None:
                conn.close()

    def release(self, scope: str, key: str, token: str) -> bool:
        conn = self._conn()
        try:
            cur = conn.execute(
                "DELETE FROM idempotency_records WHERE scope=? AND key=? "
                "AND status='pending' AND owner_token=?",
                (scope, key, token),
            )
            conn.commit()
            return cur.rowcount == 1
        finally:
            if self._persistent_conn is None:
                conn.close()

    def purge(self, completed_ttl_seconds: float = 86400.0) -> int:
        """Remove old completed records; safe to call from a maintenance task."""
        cutoff = time.time() - max(1.0, float(completed_ttl_seconds))
        conn = self._conn()
        try:
            cur = conn.execute(
                "DELETE FROM idempotency_records WHERE status='completed' AND updated_at<?",
                (cutoff,),
            )
            conn.commit()
            return cur.rowcount
        finally:
            if self._persistent_conn is None:
                conn.close()

    def close(self) -> None:
        if self._persistent_conn is not None:
            self._persistent_conn.close()
            self._persistent_conn = None


# ── Redis backend ──────────────────────────────────────────────────────

_CLAIM_LUA = """
local key = KEYS[1]
local request_hash = ARGV[1]
local token = ARGV[2]
local pending_ttl_ms = tonumber(ARGV[3])

local status = redis.call('HGET', key, 'status')
if not status then
    redis.call('HSET', key,
        'request_hash', request_hash,
        'status', 'pending',
        'owner_token', token,
        'created_at', ARGV[4],
        'updated_at', ARGV[4])
    redis.call('PEXPIRE', key, pending_ttl_ms)
    return {'claimed'}
end

local stored_hash = redis.call('HGET', key, 'request_hash')
if stored_hash ~= request_hash then
    return {'conflict'}
end

if status == 'completed' then
    local status_code = redis.call('HGET', key, 'status_code') or '200'
    local content_type = redis.call('HGET', key, 'content_type') or 'application/json'
    local body = redis.call('HGET', key, 'response_body') or ''
    return {'replay', status_code, content_type, body}
end

return {'in_progress'}
"""

_FINALIZE_LUA = """
local key = KEYS[1]
local token = ARGV[1]
local status = redis.call('HGET', key, 'status')
local owner = redis.call('HGET', key, 'owner_token')
if status ~= 'pending' or owner ~= token then
    return 0
end
redis.call('HSET', key,
    'status', 'completed',
    'status_code', ARGV[2],
    'content_type', ARGV[3],
    'response_body', ARGV[4],
    'updated_at', ARGV[5])
redis.call('HDEL', key, 'owner_token')
redis.call('PEXPIRE', key, tonumber(ARGV[6]))
return 1
"""

_RELEASE_LUA = """
local key = KEYS[1]
local token = ARGV[1]
if redis.call('HGET', key, 'status') ~= 'pending' then
    return 0
end
if redis.call('HGET', key, 'owner_token') ~= token then
    return 0
end
return redis.call('DEL', key)
"""


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    return str(value)


class RedisIdempotencyStore:
    """Redis-backed idempotency store using atomic Lua state transitions.

    Key layout: ``{prefix}:{quoted_scope}:{quoted_key}`` as a Redis Hash with
    ``request_hash / status / status_code / content_type / response_body /
    owner_token`` fields.  A pending claim expires after ``pending_ttl_seconds``
    so a killed worker cannot hold the key forever; a completed response expires
    after ``completed_ttl_seconds``.
    """

    def __init__(
        self,
        redis_url: Optional[str] = None,
        *,
        client: Any = None,
        pending_ttl_seconds: float = 300.0,
        completed_ttl_seconds: float = 86400.0,
        key_prefix: str = "idem",
        socket_timeout: float = 5.0,
    ) -> None:
        self.pending_ttl_seconds = max(0.05, float(pending_ttl_seconds))
        self.completed_ttl_seconds = max(0.05, float(completed_ttl_seconds))
        self.pending_ttl_ms = max(50, int(self.pending_ttl_seconds * 1000))
        self.completed_ttl_ms = max(50, int(self.completed_ttl_seconds * 1000))
        self.key_prefix = key_prefix
        self._owns_client = client is None
        if client is not None:
            self._client = client
        else:
            import redis  # optional dependency, imported lazily

            if not redis_url:
                raise ValueError(
                    "RedisIdempotencyStore requires redis_url or an injected client"
                )
            self._client = redis.Redis.from_url(
                redis_url,
                decode_responses=True,
                socket_connect_timeout=socket_timeout,
                socket_timeout=socket_timeout,
                health_check_interval=30,
            )
        # Script objects are reusable and cache EVALSHA internally.
        self._claim_script = self._client.register_script(_CLAIM_LUA)
        self._finalize_script = self._client.register_script(_FINALIZE_LUA)
        self._release_script = self._client.register_script(_RELEASE_LUA)

    @staticmethod
    def fingerprint(payload: Any) -> str:
        """Return a stable SHA-256 fingerprint without retaining the payload."""
        encoded = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            default=str,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _key(self, scope: str, key: str) -> str:
        return (
            f"{self.key_prefix}:{quote(str(scope), safe='')}:"
            f"{quote(str(key), safe='')}"
        )

    def ping(self) -> bool:
        return bool(self._client.ping())

    def claim(self, scope: str, key: str, request_hash: str) -> IdempotencyResult:
        token = secrets.token_urlsafe(24)
        raw = self._claim_script(
            keys=[self._key(scope, key)],
            args=[
                request_hash,
                token,
                self.pending_ttl_ms,
                time.time(),
            ],
        )
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8")
        if isinstance(raw, str):
            raw = [raw]
        parts = [_as_text(item) for item in (raw or [])]
        status = parts[0] if parts else ""
        if status == "claimed":
            return IdempotencyResult(status="claimed", token=token)
        if status == "replay":
            status_code = int(parts[1]) if len(parts) > 1 and parts[1] else 200
            content_type = parts[2] if len(parts) > 2 and parts[2] else "application/json"
            body = parts[3] if len(parts) > 3 else ""
            return IdempotencyResult(
                status="replay",
                status_code=status_code,
                content_type=content_type,
                response_body=body,
            )
        if status == "conflict":
            return IdempotencyResult(status="conflict")
        return IdempotencyResult(status="in_progress")

    def finalize(
        self,
        scope: str,
        key: str,
        token: str,
        response: Any,
        status_code: int = 200,
        content_type: str = "application/json",
    ) -> bool:
        body = response if isinstance(response, str) else json.dumps(
            response, ensure_ascii=False, separators=(",", ":"), default=str
        )
        result = self._finalize_script(
            keys=[self._key(scope, key)],
            args=[
                token,
                int(status_code),
                content_type,
                body,
                time.time(),
                self.completed_ttl_ms,
            ],
        )
        return bool(int(result or 0))

    def release(self, scope: str, key: str, token: str) -> bool:
        result = self._release_script(
            keys=[self._key(scope, key)],
            args=[token],
        )
        return bool(int(result or 0))

    def purge(self, completed_ttl_seconds: float = 86400.0) -> int:
        """Redis expires keys via TTL; kept for interface parity with SQLite."""
        return 0

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            try:
                self._client.close()
            except Exception:  # noqa: BLE001
                pass


def create_idempotency_store(
    db_path: str,
    *,
    pending_ttl_seconds: float = 300.0,
    completed_ttl_seconds: float = 86400.0,
    backend: Optional[str] = None,
    redis_url: Optional[str] = None,
    redis_client: Any = None,
) -> Any:
    """Build the configured idempotency backend.

    ``backend`` / ``redis_url`` fall back to ``IDEMPOTENCY_BACKEND`` and
    ``REDIS_URL``.  When neither is configured we keep SQLite so a bare local
    checkout still works; setting ``REDIS_URL`` selects Redis automatically,
    and ``IDEMPOTENCY_BACKEND=redis`` forces it.
    """
    selected = (
        backend if backend is not None else os.environ.get("IDEMPOTENCY_BACKEND", "")
    ).strip().lower()
    url = (
        redis_url if redis_url is not None else os.environ.get("REDIS_URL", "")
    ).strip()
    if not selected:
        selected = "redis" if url or redis_client is not None else "sqlite"

    if selected == "redis":
        if not url and redis_client is None:
            raise ValueError("IDEMPOTENCY_BACKEND=redis requires REDIS_URL")
        logger.info("Idempotency backend: redis")
        return RedisIdempotencyStore(
            url or None,
            client=redis_client,
            pending_ttl_seconds=pending_ttl_seconds,
            completed_ttl_seconds=completed_ttl_seconds,
        )
    if selected == "sqlite":
        logger.info("Idempotency backend: sqlite")
        return IdempotencyStore(
            db_path,
            pending_ttl_seconds=pending_ttl_seconds,
        )
    raise ValueError(
        f"unsupported idempotency backend {selected!r}; expected 'redis' or 'sqlite'"
    )


__all__ = [
    "IdempotencyResult",
    "IdempotencyStore",
    "RedisIdempotencyStore",
    "create_idempotency_store",
]

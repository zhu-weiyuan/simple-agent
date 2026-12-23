import time

import fakeredis
import pytest

from my_agent.idempotency import (
    IdempotencyStore,
    RedisIdempotencyStore,
    create_idempotency_store,
)


@pytest.fixture
def redis_store():
    client = fakeredis.FakeRedis(decode_responses=True)
    store = RedisIdempotencyStore(client=client)
    yield store
    store.close()


def test_redis_claim_finalize_and_replay(redis_store):
    first = redis_store.claim("tenant:user", "req-1", "hash-1")
    assert first.status == "claimed"
    assert first.token

    assert redis_store.finalize(
        "tenant:user", "req-1", first.token,
        {"reply": "你好"}, 201, "application/json",
    )
    replay = redis_store.claim("tenant:user", "req-1", "hash-1")
    assert replay.status == "replay"
    assert replay.status_code == 201
    assert replay.content_type == "application/json"
    assert replay.response_body == '{"reply":"你好"}'


def test_redis_conflict_and_in_progress(redis_store):
    first = redis_store.claim("tenant:user", "req-1", "hash-1")
    assert first.status == "claimed"
    assert redis_store.claim("tenant:user", "req-1", "hash-2").status == "conflict"
    assert redis_store.claim("tenant:user", "req-1", "hash-1").status == "in_progress"


def test_redis_release_and_token_binding(redis_store):
    first = redis_store.claim("scope", "key", "hash")
    assert first.token
    assert not redis_store.finalize("scope", "key", "wrong-token", {"bad": True})
    assert not redis_store.release("scope", "key", "wrong-token")
    assert redis_store.release("scope", "key", first.token)

    retry = redis_store.claim("scope", "key", "hash")
    assert retry.status == "claimed"
    assert retry.token != first.token
    assert not redis_store.finalize("scope", "key", first.token, {"stale": True})
    assert redis_store.finalize("scope", "key", retry.token, {"ok": True})


def test_redis_scope_isolation_with_shared_client():
    client = fakeredis.FakeRedis(decode_responses=True)
    store_a = RedisIdempotencyStore(client=client)
    store_b = RedisIdempotencyStore(client=client)
    assert store_a.claim("tenant-a:user", "same-key", "same-hash").status == "claimed"
    assert store_b.claim("tenant-b:user", "same-key", "same-hash").status == "claimed"
    assert store_b.claim("tenant-a:user", "same-key", "same-hash").status == "in_progress"


def test_redis_pending_ttl_expires_abandoned_lease():
    client = fakeredis.FakeRedis(decode_responses=True)
    store = RedisIdempotencyStore(client=client, pending_ttl_seconds=0.1)
    first = store.claim("scope", "key", "hash")
    assert first.status == "claimed"
    time.sleep(0.2)
    reclaimed = store.claim("scope", "key", "hash")
    assert reclaimed.status == "claimed"
    assert reclaimed.token != first.token
    assert not store.finalize("scope", "key", first.token, {"stale": True})
    assert store.finalize("scope", "key", reclaimed.token, {"fresh": True})


def test_redis_completed_ttl_expires_replay():
    client = fakeredis.FakeRedis(decode_responses=True)
    store = RedisIdempotencyStore(
        client=client, pending_ttl_seconds=1, completed_ttl_seconds=0.1,
    )
    first = store.claim("scope", "key", "hash")
    assert store.finalize("scope", "key", first.token, {"ok": True})
    time.sleep(0.2)
    again = store.claim("scope", "key", "hash")
    assert again.status == "claimed"


def test_redis_only_digest_and_response_are_stored():
    client = fakeredis.FakeRedis(decode_responses=True)
    store = RedisIdempotencyStore(client=client)
    raw_message = "这是一条不能出现在幂等记录里的原始消息"
    digest = store.fingerprint({"message": raw_message})
    claimed = store.claim("scope", "key", digest)
    assert store.finalize("scope", "key", claimed.token, {"reply": "ok"})

    values = {}
    for key in client.scan_iter("idem:*"):
        values[key] = client.hgetall(key)
    assert len(values) == 1
    record = next(iter(values.values()))
    assert raw_message not in record["request_hash"]
    assert raw_message not in record["response_body"]


def test_factory_selects_redis_or_sqlite(tmp_path, monkeypatch):
    client = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setenv("IDEMPOTENCY_BACKEND", "redis")
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:6379/0")
    redis_backed = create_idempotency_store(str(tmp_path / "idem.db"), redis_client=client)
    assert isinstance(redis_backed, RedisIdempotencyStore)

    monkeypatch.setenv("IDEMPOTENCY_BACKEND", "sqlite")
    sqlite_backed = create_idempotency_store(str(tmp_path / "idem.db"))
    assert isinstance(sqlite_backed, IdempotencyStore)
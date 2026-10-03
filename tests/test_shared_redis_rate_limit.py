"""Focused tests for the Redis window used by WebSocket rate limiting."""

import pytest

from app.core.rate_limit import allow_redis_window


class FakeRedis:
    def __init__(self):
        self.values = {}
        self.expiries = {}

    async def incr(self, key):
        self.values[key] = self.values.get(key, 0) + 1
        return self.values[key]

    async def expire(self, key, seconds):
        self.expiries[key] = seconds


@pytest.mark.asyncio
async def test_redis_window_is_shared_and_sets_ttl(monkeypatch):
    redis = FakeRedis()

    async def fake_get_redis():
        return redis

    monkeypatch.setattr("app.core.redis.get_redis", fake_get_redis)

    assert await allow_redis_window("ws-message", "user-1", 2) is True
    assert await allow_redis_window("ws-message", "user-1", 2) is True
    assert await allow_redis_window("ws-message", "user-1", 2) is False
    assert await allow_redis_window("ws-message", "user-2", 2) is True
    assert redis.expiries["fileserver:rate:ws-message:user-1"] == 60


@pytest.mark.asyncio
async def test_redis_window_fails_closed_when_redis_is_unavailable(monkeypatch):
    async def unavailable():
        raise ConnectionError("redis unavailable")

    monkeypatch.setattr("app.core.redis.get_redis", unavailable)
    assert await allow_redis_window("ws-connect", "127.0.0.1", 1) is False

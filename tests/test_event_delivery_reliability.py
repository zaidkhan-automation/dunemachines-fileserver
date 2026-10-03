"""Small contract tests for durable event publication.

The consumer's Redis replay loop is deliberately integration-tested by the
deployment suite; these tests keep the producer's outage and envelope
contracts fast and deterministic.
"""
from unittest.mock import AsyncMock

import pytest

from app.events import producers
from app.events.event_types import EventType


class FakeRedis:
    def __init__(self, publish_error=None):
        self.publish_error = publish_error
        self.values = {}
        self.zset = {}
        self.published = []

    async def set(self, key, value, **kwargs):
        self.values[key] = value
        return True

    async def zadd(self, key, values):
        self.zset.update(values)
        return 1

    async def publish(self, channel, value):
        if self.publish_error:
            raise self.publish_error
        self.published.append((channel, value))
        return 1


@pytest.mark.asyncio
async def test_must_deliver_event_is_recorded_before_pubsub_publish(monkeypatch):
    redis = FakeRedis()
    monkeypatch.setattr(producers, "get_redis", AsyncMock(return_value=redis))

    assert await producers.publish_event(EventType.ASSET_UPDATED, {"org_id": "o", "asset_id": "a"})
    assert len(redis.published) == 1
    event_id = next(iter(redis.zset))
    assert producers.EVENT_DATA_PREFIX + event_id in redis.values
    assert '"must_deliver": true' in redis.values[producers.EVENT_DATA_PREFIX + event_id]


@pytest.mark.asyncio
async def test_must_deliver_publication_retries_a_redis_outage(monkeypatch):
    redis = FakeRedis(publish_error=ConnectionError("redis down"))
    monkeypatch.setattr(producers, "get_redis", AsyncMock(return_value=redis))
    monkeypatch.setattr(producers.asyncio, "sleep", AsyncMock())

    assert not await producers.publish_event(EventType.ASSET_CREATED, {"org_id": "o"})
    assert producers.get_redis.await_count == producers.PUBLISH_RETRIES


@pytest.mark.asyncio
async def test_non_durable_events_keep_the_pubsub_only_path(monkeypatch):
    redis = FakeRedis()
    monkeypatch.setattr(producers, "get_redis", AsyncMock(return_value=redis))

    assert await producers.publish_event(EventType.FILE_CONTENT_EDIT, {"org_id": "o"})
    assert redis.published
    assert not redis.zset
    assert not redis.values

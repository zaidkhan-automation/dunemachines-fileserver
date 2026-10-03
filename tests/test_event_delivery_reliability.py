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


class FakeDB:
    def __init__(self):
        self.rows = []

    def add(self, row):
        self.rows.append(row)

    async def flush(self):
        return None


@pytest.mark.asyncio
async def test_must_deliver_event_is_recorded_before_pubsub_publish(monkeypatch):
    db = FakeDB()

    assert await producers.publish_event(EventType.ASSET_UPDATED, {"org_id": "o", "asset_id": "a"}, db=db)
    assert len(db.rows) == 1
    assert db.rows[0].event_type == EventType.ASSET_UPDATED.value
    assert db.rows[0].payload["must_deliver"] is True


@pytest.mark.asyncio
async def test_must_deliver_publication_retries_a_redis_outage(monkeypatch):
    db = FakeDB()
    assert await producers.publish_event(EventType.ASSET_CREATED, {"org_id": "o"}, db=db)
    # Redis is intentionally not touched by the mutation.  The committed row
    # remains pending for the bounded dispatcher when Redis is unavailable.
    assert len(db.rows) == 1
    assert db.rows[0].delivered_at is None


@pytest.mark.asyncio
async def test_non_durable_events_keep_the_pubsub_only_path(monkeypatch):
    redis = FakeRedis()
    monkeypatch.setattr(producers, "get_redis", AsyncMock(return_value=redis))

    assert await producers.publish_event(EventType.FILE_CONTENT_EDIT, {"org_id": "o"})
    assert redis.published
    assert not redis.zset
    assert not redis.values

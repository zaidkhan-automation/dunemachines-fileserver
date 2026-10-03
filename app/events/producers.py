"""
Event producers — publish events to Redis pub/sub.
"""
import json
import logging
import uuid
import asyncio
from datetime import datetime
from typing import Any, Dict
from app.core.redis import get_redis
from app.events.event_types import EventType

logger = logging.getLogger(__name__)

# Redis Pub/Sub is intentionally used for low-latency fan-out, but it has no
# replay after a subscriber disconnects.  These event types also get a small
# Redis-backed retry ledger so a transient outage or worker restart cannot
# silently lose a state transition.
MUST_DELIVER_EVENTS = frozenset({
    EventType.ASSET_CREATED,
    EventType.ASSET_UPDATED,
    EventType.ASSET_DELETED,
    EventType.ASSET_UPLOAD_COMPLETE,
})
EVENT_RETRY_ZSET = "fileserver:events:retry"
EVENT_DATA_PREFIX = "fileserver:event:data:"
PUBLISH_RETRIES = 3
PUBLISH_RETRY_DELAY_SECONDS = 0.1


async def publish_event(
    event_type: EventType,
    payload: Dict[str, Any],
    channel: str = "fileserver:events",
    *,
    must_deliver: bool = None,
):
    """Publish event to Redis pub/sub channel."""
    event = {
        # Lets workers coordinate idempotent handling without changing
        # the public event payload delivered to clients.
        "event_id": uuid.uuid4().hex,
        "type": event_type.value,
        "payload": payload,
        "timestamp": datetime.utcnow().isoformat(),
    }
    durable = event_type in MUST_DELIVER_EVENTS if must_deliver is None else must_deliver
    event["must_deliver"] = durable
    encoded = json.dumps(event)
    last_error = None
    for attempt in range(PUBLISH_RETRIES):
        try:
            redis = await get_redis()
            if durable:
                # Write the replay record before Pub/Sub.  If publish fails,
                # the consumer's reaper can still recover this event.
                await redis.set(EVENT_DATA_PREFIX + event["event_id"], encoded, ex=86400)
                await redis.zadd(EVENT_RETRY_ZSET, {event["event_id"]: 0})
            await redis.publish(channel, encoded)
            logger.debug(f"Event published: {event_type.value}")
            return True
        except Exception as exc:
            last_error = exc
            if attempt + 1 < PUBLISH_RETRIES:
                await asyncio.sleep(PUBLISH_RETRY_DELAY_SECONDS * (attempt + 1))
    logger.error("Failed to publish event %s after %d attempts: %s", event_type.value, PUBLISH_RETRIES, last_error)
    return False


async def publish_asset_created(asset_id: str, org_id: str, asset_type: str):
    await publish_event(EventType.ASSET_CREATED, {
        "asset_id": asset_id,
        "org_id": org_id,
        "asset_type": asset_type,
    })


async def publish_upload_complete(asset_id: str, org_id: str, object_key: str):
    await publish_event(EventType.ASSET_UPLOAD_COMPLETE, {
        "asset_id": asset_id,
        "org_id": org_id,
        "object_key": object_key,
    })

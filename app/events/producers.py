"""
Event producers — publish events to Redis pub/sub.
"""
import json
import logging
import uuid
import asyncio
from datetime import datetime, timedelta
from typing import Any, Dict
from app.core.redis import get_redis
from app.events.event_types import EventType
from app.models.outbox import OutboxEvent
from sqlalchemy import select, or_, and_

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
OUTBOX_BATCH_SIZE = 25
OUTBOX_MAX_ATTEMPTS = 8
OUTBOX_LEASE_SECONDS = 60


async def dispatch_outbox():
    """Publish committed outbox rows with bounded, crash-recoverable claims."""
    from app.core.database import AsyncSessionLocal
    while True:
        try:
            now = datetime.utcnow()
            async with AsyncSessionLocal() as db:
                async with db.begin():
                    rows = (await db.execute(
                        select(OutboxEvent)
                        .where(
                            OutboxEvent.delivered_at.is_(None),
                            OutboxEvent.attempt_count < OUTBOX_MAX_ATTEMPTS,
                            OutboxEvent.next_attempt_at <= now,
                            or_(OutboxEvent.locked_until.is_(None), OutboxEvent.locked_until < now),
                        )
                        .order_by(OutboxEvent.created_at)
                        .with_for_update(skip_locked=True)
                        .limit(OUTBOX_BATCH_SIZE)
                    )).scalars().all()
                    for row in rows:
                        row.locked_until = now + timedelta(seconds=OUTBOX_LEASE_SECONDS)
                        row.attempt_count += 1
                # Publish outside the claim transaction; the lease allows
                # another worker to recover if this process dies.
                for row in rows:
                    try:
                        redis = await get_redis()
                        await redis.publish("fileserver:events", json.dumps(row.payload, default=str))
                        async with db.begin():
                            row.delivered_at = datetime.utcnow()
                            row.locked_until = None
                            row.last_error = None
                    except Exception as exc:
                        async with db.begin():
                            row.locked_until = None
                            row.last_error = type(exc).__name__
                            row.next_attempt_at = datetime.utcnow() + timedelta(
                                seconds=min(300, 2 ** min(row.attempt_count, 8))
                            )
            await asyncio.sleep(1 if rows else 2)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Outbox dispatcher cycle failed")
            await asyncio.sleep(2)


async def publish_event(
    event_type: EventType,
    payload: Dict[str, Any],
    channel: str = "fileserver:events",
    *,
    must_deliver: bool = None,
    db=None,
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
    if durable and db is None:
        # A business mutation must provide its live transaction.  Falling
        # back to Redis here would reintroduce a commit/publish loss window.
        logger.error("durable event %s requires the originating DB transaction", event_type.value)
        return False
    event["must_deliver"] = durable
    # DB-originated durable events are inserted into the same AsyncSession as
    # the business mutation. The dispatcher publishes them to Redis only
    # after that transaction commits.
    if durable and db is not None:
        db.add(OutboxEvent(
            id=uuid.UUID(event["event_id"]),
            event_type=event_type.value,
            payload=event,
            created_at=datetime.utcnow(),
            next_attempt_at=datetime.utcnow(),
        ))
        await db.flush()
        return True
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


async def publish_asset_created(asset_id: str, org_id: str, asset_type: str, db=None):
    await publish_event(EventType.ASSET_CREATED, {
        "asset_id": asset_id,
        "org_id": org_id,
        "asset_type": asset_type,
    }, db=db)


async def publish_upload_complete(asset_id: str, org_id: str, object_key: str, db=None):
    await publish_event(EventType.ASSET_UPLOAD_COMPLETE, {
        "asset_id": asset_id,
        "org_id": org_id,
        "object_key": object_key,
    }, db=db)

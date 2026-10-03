"""
Event consumers — subscribe to Redis pub/sub and dispatch to workers.
Auto-reconnects on connection drop.
"""
import json
import asyncio
import logging
import hashlib
from contextlib import suppress
from app.core.redis import get_redis
from app.events.event_types import EventType

logger = logging.getLogger(__name__)

# event_type.value -> list of handler coroutine functions. Must be a list,
# not a single slot — app.workers.ai.embeddings and app.workers.files.thumbnails
# both subscribe to EventType.ASSET_UPLOAD_COMPLETE (one does text/embedding
# extraction and is the only code that ever advances status to READY; the
# other does thumbnail generation). A single-slot dict silently let whichever
# module was imported last (thumbnails, per _load_workers()'s import order)
# overwrite the other's registration, so the embeddings handler — and the
# READY status transition — never ran for a single asset since this repo's
# initial commit (2026-08-19 production investigation: 378 assets stuck in
# 'processing' going back to 2026-05-19, 100% reproducible, zero errors
# logged since nothing was actually failing/throwing).
HANDLERS: dict[str, list] = {}

MAX_PENDING_EVENTS = 100
MAX_HANDLER_TASKS = 8
EVENT_LOCK_SECONDS = 300


def on_event(event_type: EventType):
    """Decorator to register an event handler. Multiple handlers may
    subscribe to the same event type — all of them run."""
    def decorator(func):
        HANDLERS.setdefault(event_type.value, []).append(func)
        return func
    return decorator


async def start_consumer(channel: str = "fileserver:events"):
    """Start a bounded, idempotent Redis event consumer.

    Pub/sub intentionally fan-outs to every application worker.  Worker
    handlers, however, are side effects and must run once per event.  The
    producer supplies an event_id and workers coordinate a short Redis lock
    per event/handler.  A bounded queue prevents a Redis burst from creating
    one task per message.
    """
    logger.info(f"Event consumer started on channel: {channel}")

    pending: asyncio.Queue = asyncio.Queue(maxsize=MAX_PENDING_EVENTS)
    active: set[asyncio.Task] = set()

    async def dispatch(event: dict):
        event_type = event.get("type")
        payload = event.get("payload", {})
        event_id = event.get("event_id")
        if not event_id:
            # Backwards-compatible protection for older publishers.  The
            # timestamp makes distinct publications of the same payload
            # independent while still deduplicating worker fan-out.
            raw = json.dumps(
                [event_type, event.get("timestamp"), payload],
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode()
            event_id = hashlib.sha256(raw).hexdigest()

        redis = await get_redis()
        for handler in HANDLERS.get(event_type, []):
            name = f"{handler.__module__}.{handler.__qualname__}"
            lock_key = f"fileserver:event:{event_id}:{name}"
            try:
                won = await redis.set(lock_key, "1", nx=True, ex=EVENT_LOCK_SECONDS)
            except Exception as exc:
                # Do not run a side-effecting handler independently in every
                # worker when the shared lock is unavailable.  The event is
                # logged and dropped from this bounded delivery attempt; a
                # producer/reconciliation path can retry it explicitly.
                logger.error("Event deduplication unavailable; skipping event: %s", exc)
                won = False
            if won:
                task = asyncio.create_task(handler(payload))
                active.add(task)
                task.add_done_callback(active.discard)

    async def dispatcher():
        while True:
            event = await pending.get()
            try:
                while len(active) >= MAX_HANDLER_TASKS:
                    if active:
                        await asyncio.wait(active, return_when=asyncio.FIRST_COMPLETED)
                await dispatch(event)
            except Exception as exc:
                logger.error("Event consumer dispatch error: %s", exc)
            finally:
                pending.task_done()

    dispatcher_task = asyncio.create_task(dispatcher())

    try:
        while True:
            pubsub = None
            try:
                redis = await get_redis()
                pubsub = redis.pubsub()
                await pubsub.subscribe(channel)
                logger.info(f"Redis pubsub subscribed to: {channel}")

                async for message in pubsub.listen():
                    if message["type"] != "message":
                        continue
                    try:
                        event = json.loads(message["data"])
                        try:
                            pending.put_nowait(event)
                        except asyncio.QueueFull:
                            logger.warning(
                                "Dropping Redis event: bounded queue full channel=%s type=%s",
                                channel, event.get("type"),
                            )
                    except Exception as exc:
                        logger.error("Event consumer parse error: %s", exc)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Redis pubsub connection lost: %s — reconnecting in 5s...", exc)
                await asyncio.sleep(5)
            finally:
                if pubsub is not None:
                    with suppress(Exception):
                        await pubsub.unsubscribe()
                    with suppress(Exception):
                        await pubsub.aclose()
    finally:
        dispatcher_task.cancel()
        with suppress(asyncio.CancelledError):
            await dispatcher_task
        for task in list(active):
            task.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)

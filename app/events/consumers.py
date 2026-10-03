"""
Event consumers — subscribe to Redis pub/sub and dispatch to workers.
Auto-reconnects on connection drop.
"""
import json
import asyncio
import logging
import hashlib
import time
import uuid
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
EVENT_PROCESSING_SECONDS = 30
EVENT_RETRY_ZSET = "fileserver:events:retry"
EVENT_DATA_PREFIX = "fileserver:event:data:"
EVENT_DONE_PREFIX = "fileserver:event:done:"
EVENT_ATTEMPT_PREFIX = "fileserver:event:attempt:"
EVENT_DEAD_LETTER = "fileserver:events:dead"
MAX_EVENT_ATTEMPTS = 5
RETRY_INTERVAL_SECONDS = 1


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

    async def finish_durable(event_id: str, handler_name: str, handler_count: int):
        redis = await get_redis()
        done_key = EVENT_DONE_PREFIX + event_id
        await redis.sadd(done_key, handler_name)
        await redis.expire(done_key, 86400)
        if await redis.scard(done_key) >= handler_count:
            await redis.zrem(EVENT_RETRY_ZSET, event_id)
            await redis.delete(EVENT_DATA_PREFIX + event_id)
            await redis.delete(EVENT_ATTEMPT_PREFIX + event_id)

    async def _heartbeat(lock_key: str, lock_value: str):
        # Compare-and-expire is atomic: a late heartbeat cannot extend a
        # lease that has expired and already been acquired by another worker.
        script = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('expire', KEYS[1], ARGV[2]) else return 0 end"
        while True:
            await asyncio.sleep(EVENT_PROCESSING_SECONDS // 3)
            try:
                redis = await get_redis()
                await redis.eval(script, 1, lock_key, lock_value, EVENT_PROCESSING_SECONDS)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Keep the durable record intact.  If Redis remains down the
                # lease eventually expires and replay is bounded by the
                # event ledger rather than losing the event.
                logger.warning("MUST_DELIVER lock heartbeat unavailable: %s", exc)

    async def run_handler(handler, payload, event_id, handler_name, handler_count, lock_key, lock_value):
        heartbeat = asyncio.create_task(_heartbeat(lock_key, lock_value))
        try:
            await handler(payload)
            await finish_durable(event_id, handler_name, handler_count)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Leave the replay record in place.  The short processing lock
            # expires after a crash; an explicit retry is scheduled here for
            # normal failures.
            with suppress(Exception):
                redis = await get_redis()
                await redis.zadd(EVENT_RETRY_ZSET, {event_id: 0})
            logger.exception("MUST_DELIVER handler failed event=%s handler=%s", event_id, handler_name)
        finally:
            heartbeat.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat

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

        handlers = HANDLERS.get(event_type, [])
        redis = await get_redis()
        durable = bool(event.get("must_deliver"))
        started = 0
        for handler in handlers:
            # The retry scanner invokes dispatch directly, so enforce the
            # same bounded active-handler cap here as the pub/sub dispatcher.
            # Leaving the durable record in the retry ledger lets a later
            # scan retry it without creating an unbounded task set.
            if len(active) >= MAX_HANDLER_TASKS:
                break
            name = f"{handler.__module__}.{handler.__qualname__}"
            if durable:
                if await redis.sismember(EVENT_DONE_PREFIX + event_id, name):
                    continue
                lock_key = f"fileserver:event:processing:{event_id}:{name}"
                lock_value = uuid.uuid4().hex
                try:
                    won = await redis.set(lock_key, lock_value, nx=True, ex=EVENT_PROCESSING_SECONDS)
                except Exception as exc:
                    logger.error("MUST_DELIVER lock unavailable; retaining event: %s", exc)
                    continue
                if won:
                    task = asyncio.create_task(run_handler(
                        handler, payload, event_id, name, len(handlers), lock_key, lock_value,
                    ))
                    active.add(task)
                    task.add_done_callback(active.discard)
                    started += 1
                continue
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
                started += 1
        return started

    async def retry_durable_events():
        """Replay due durable events; the zset survives Pub/Sub disconnects."""
        while True:
            try:
                redis = await get_redis()
                now = time.time()
                ids = await redis.zrangebyscore(EVENT_RETRY_ZSET, 0, now, start=0, num=MAX_PENDING_EVENTS)
                for event_id in ids:
                    raw = await redis.get(EVENT_DATA_PREFIX + event_id)
                    if not raw:
                        await redis.zrem(EVENT_RETRY_ZSET, event_id)
                        continue
                    try:
                        event = json.loads(raw)
                    except (TypeError, ValueError):
                        await redis.zrem(EVENT_RETRY_ZSET, event_id)
                        continue
                    attempts_raw = await redis.get(EVENT_ATTEMPT_PREFIX + event_id)
                    attempts = int(attempts_raw or 0)
                    if attempts >= MAX_EVENT_ATTEMPTS:
                        await redis.zrem(EVENT_RETRY_ZSET, event_id)
                        await redis.rpush(EVENT_DEAD_LETTER, raw)
                        logger.error("MUST_DELIVER retries exhausted event=%s", event_id)
                        continue
                    # Give the handler time to finish before another worker
                    # scans the same durable record.  A failed handler puts
                    # the event back at score 0 immediately.
                    await redis.zadd(EVENT_RETRY_ZSET, {event_id: now + RETRY_INTERVAL_SECONDS})
                    started = await dispatch(event)
                    if started:
                        await redis.incr(EVENT_ATTEMPT_PREFIX + event_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("MUST_DELIVER retry scan unavailable: %s", exc)
            await asyncio.sleep(RETRY_INTERVAL_SECONDS)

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
    retry_task = asyncio.create_task(retry_durable_events())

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
        retry_task.cancel()
        with suppress(asyncio.CancelledError):
            await dispatcher_task
        with suppress(asyncio.CancelledError):
            await retry_task
        for task in list(active):
            task.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)

"""R2: real-time signals for the in-app notification center.

The socket is a "something changed, refetch" signal and nothing more. REST (`/api/v1/notifications/*`, PostgreSQL)
stays the only source of truth: an event carries ids and counts only, never a title, body, link or template key, and
a client that misses events (closed tab, dropped socket, Redis restart, feature off) recovers everything by
refetching. Polling keeps working unchanged.

Same proven shape as whatsapp-service's realtime channel (`whatsapp-service/app/api/v1/realtime.py` and
`app/services/realtime_publisher.py`), with two hardenings:

- Tickets are consumed atomically (`GETDEL`), so a ticket cannot open two sockets even when both arrive at the same
  moment, and Redis stores only the ticket's SHA-256, never the ticket itself.
- Publishing has a deadline and a cooldown: an unreachable or hung Redis never fails, rolls back or noticeably slows
  the database write it follows (dispatch worker, mark read).

Events (JSON text frames, `{"event": ..., "data": {...}}`):

- `ready`: sent once after the connection is accepted, with the heartbeat interval and the connection lifetime.
  The client should refetch the unread count and any open list then (it may have missed events while connecting).
- `notification.created`: `{"id"}` — a new in-app notification was committed for this user.
- `notification.read`: `{"ids": [...]}` — these notifications were marked read (another tab or device).
- `notification.read_all`: `{"marked_read": n}` — mark-all-read marked `n` notifications.
- `heartbeat`: `{}` — nothing happened for `NOTIFICATIONS_REALTIME_HEARTBEAT_SECONDS`.

Every event is published only after its database transaction has committed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import time
import uuid
from collections.abc import Callable, Iterable
from functools import lru_cache
from typing import Any

from app.core.config import Settings, get_settings
from app.core.redis import get_redis_client
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient

logger = get_logger("notification-service.realtime")

EVENT_READY = "ready"
EVENT_HEARTBEAT = "heartbeat"
EVENT_CREATED = "notification.created"
EVENT_READ = "notification.read"
EVENT_READ_ALL = "notification.read_all"

# The only events a socket relays from Redis. Anything else on the channel is dropped.
RELAYED_EVENTS = frozenset({EVENT_CREATED, EVENT_READ, EVENT_READ_ALL})
# The only `data` keys each relayed event may carry. Enforced when publishing and again when relaying.
EVENT_DATA_KEYS: dict[str, frozenset[str]] = {
    EVENT_CREATED: frozenset({"id"}),
    EVENT_READ: frozenset({"ids"}),
    EVENT_READ_ALL: frozenset({"marked_read"}),
}

_TICKET_KEY_PREFIX = "notification:realtime:ticket:"
# `secrets.token_urlsafe(32)` is 43 characters; anything much longer is not one of ours.
_MAX_TICKET_LENGTH = 128
# A mark-read event never lists more ids than this (mark-all-read sends a count instead).
_MAX_IDS_PER_EVENT = 100


def user_channel(user_id: uuid.UUID) -> str:
    """The one Pub/Sub channel a user's sockets subscribe to. Isolation is structural: a socket subscribes to the
    channel of the user its ticket was minted for, and to nothing else."""
    return f"notification:events:user:{user_id}"


def _ticket_key(ticket: str) -> str:
    return _TICKET_KEY_PREFIX + hashlib.sha256(ticket.encode("utf-8")).hexdigest()


async def mint_ticket(redis: RedisClient, *, user_id: uuid.UUID, ttl_seconds: int) -> str:
    """A new single-use ticket for `user_id`, valid for `ttl_seconds`. Redis keeps only its hash."""
    ticket = secrets.token_urlsafe(32)
    await redis.client.set(_ticket_key(ticket), json.dumps({"user_id": str(user_id)}), ex=ttl_seconds, nx=True)
    return ticket


async def consume_ticket(redis: RedisClient, ticket: str | None) -> uuid.UUID | None:
    """The user a ticket was minted for, or `None` (missing, malformed, expired or already used). Atomic: `GETDEL`
    reads and deletes in one step, so of two sockets presenting the same ticket at once, exactly one gets a user.
    Redis errors propagate (the caller refuses the socket)."""
    if not ticket or len(ticket) > _MAX_TICKET_LENGTH:
        return None
    raw = await redis.client.getdel(_ticket_key(ticket))
    if raw is None:
        return None
    try:
        return uuid.UUID(json.loads(raw)["user_id"])
    except (ValueError, TypeError, KeyError):
        return None


def build_event(event: str, data: dict[str, Any]) -> str:
    """The wire form of a relayed event. Refuses an unknown event or any `data` key outside its allowlist, so no
    caller can put a title, body or link on the channel by mistake."""
    allowed = EVENT_DATA_KEYS.get(event)
    if allowed is None:
        raise ValueError(f"unknown realtime event {event!r}")
    extra = set(data) - allowed
    if extra:
        raise ValueError(f"realtime event {event!r} may not carry {sorted(extra)}")
    return json.dumps({"event": event, "data": data}, separators=(",", ":"))


def relayable(raw: str) -> str | None:
    """`raw` if it is a well-formed event this socket may relay, else `None` (dropped). Defence in depth: only
    `NotificationRealtimePublisher` writes to these channels."""
    try:
        message = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(message, dict) or set(message) != {"event", "data"}:
        return None
    event, data = message["event"], message["data"]
    if event not in RELAYED_EVENTS or not isinstance(data, dict) or not set(data) <= EVENT_DATA_KEYS[event]:
        return None
    return raw


class NotificationRealtimePublisher:
    """Best-effort fan-out to a user's open sockets on any API replica. Never raises: a failure is logged (event name
    and error type only) and the caller carries on; REST and polling still show the change. After a failure,
    publishing pauses for `cooldown_seconds`, so an unreachable Redis costs one timeout per cooldown, not one per
    notification."""

    def __init__(
        self,
        *,
        enabled: bool,
        redis_provider: Callable[[], RedisClient],
        timeout_seconds: float,
        cooldown_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.enabled = enabled
        self._redis_provider = redis_provider
        self._timeout = timeout_seconds
        self._cooldown = cooldown_seconds
        self._clock = clock
        self._paused_until = 0.0

    async def _publish(self, user_id: uuid.UUID, event: str, data: dict[str, Any]) -> bool:
        if not self.enabled:
            return False
        if self._clock() < self._paused_until:
            logger.debug("notification_realtime.publish_skipped_paused", extra={"event": event})
            return False
        payload = build_event(event, data)
        try:
            redis = self._redis_provider()
            await asyncio.wait_for(redis.client.publish(user_channel(user_id), payload), timeout=self._timeout)
            return True
        except Exception as exc:  # noqa: BLE001 - best effort; the database write it follows has already committed
            self._paused_until = self._clock() + self._cooldown
            logger.warning(
                "notification_realtime.publish_failed",
                extra={"event": event, "error_type": type(exc).__name__, "paused_seconds": self._cooldown},
            )
            return False

    async def notification_created(self, *, user_id: uuid.UUID, notification_id: uuid.UUID) -> bool:
        return await self._publish(user_id, EVENT_CREATED, {"id": str(notification_id)})

    async def notifications_read(self, *, user_id: uuid.UUID, notification_ids: Iterable[uuid.UUID]) -> bool:
        ids = [str(i) for i in notification_ids]
        if not ids:
            return False
        if len(ids) > _MAX_IDS_PER_EVENT:
            # Too many to list: tell the client to refetch everything instead.
            return await self._publish(user_id, EVENT_READ_ALL, {"marked_read": len(ids)})
        return await self._publish(user_id, EVENT_READ, {"ids": ids})

    async def all_read(self, *, user_id: uuid.UUID, marked_read: int) -> bool:
        if marked_read <= 0:
            return False
        return await self._publish(user_id, EVENT_READ_ALL, {"marked_read": marked_read})


def build_publisher(settings: Settings) -> NotificationRealtimePublisher:
    return NotificationRealtimePublisher(
        enabled=settings.notifications_realtime_enabled,
        # Resolved on first publish only: with the feature off, no Redis connection is ever opened for it.
        redis_provider=get_redis_client,
        timeout_seconds=settings.notifications_realtime_publish_timeout_seconds,
        cooldown_seconds=settings.notifications_realtime_publish_cooldown_seconds,
    )


@lru_cache
def get_realtime_publisher() -> NotificationRealtimePublisher:
    """One per process (API replica or worker), so the cooldown is shared by every caller in it."""
    return build_publisher(get_settings())


class ConnectionLimiter:
    """Open sockets per user on this replica. Per process on purpose: a crashed replica takes its counts with it, so
    nothing can leak (a Redis counter could)."""

    def __init__(self) -> None:
        self._open: dict[uuid.UUID, int] = {}

    def try_acquire(self, user_id: uuid.UUID, limit: int) -> bool:
        current = self._open.get(user_id, 0)
        if current >= limit:
            return False
        self._open[user_id] = current + 1
        return True

    def release(self, user_id: uuid.UUID) -> None:
        current = self._open.get(user_id, 0)
        if current <= 1:
            self._open.pop(user_id, None)
        else:
            self._open[user_id] = current - 1

    def open_count(self, user_id: uuid.UUID) -> int:
        return self._open.get(user_id, 0)

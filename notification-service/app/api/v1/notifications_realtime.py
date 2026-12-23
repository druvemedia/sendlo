"""R2: `/api/v1/notifications/realtime/*` — the in-app notification center's real-time signal channel.

`POST /notifications/realtime/ticket` (creator JWT) mints a single-use ticket; the browser then opens
`wss://…/api/v1/notifications/realtime/stream?ticket=…`. Neither `WebSocket` nor `EventSource` can send an
`Authorization` header, so the JWT itself never goes in a URL (logs, history, `Referer`): the ticket is opaque, lives
`NOTIFICATIONS_REALTIME_TICKET_TTL_SECONDS` (30 s) and dies on first use. It grants nothing but this one socket, as
the same user. Same flow as whatsapp-service's realtime channel; see `app/services/notification_realtime.py` for the
events and what they carry (ids and counts only).

Behind `NOTIFICATIONS_REALTIME_ENABLED` (default off): while off, the ticket route answers 404 and the stream refuses
every connection.

Close codes the client sees after the socket was accepted:
- 4408: the connection reached `NOTIFICATIONS_REALTIME_MAX_CONNECTION_SECONDS`; fetch a new ticket and reconnect.
- 1011: the server lost Redis; reconnect with backoff and keep polling meanwhile.
- 1009: the client sent an oversized frame.
A refused handshake (feature off, bad/used/expired ticket, too many sockets for this user, Redis down) is closed
before it is accepted, which browsers report as a failed connection; the client should fall back to polling and
retry later with a new ticket.
"""

import asyncio
import contextlib
import time
import uuid

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect

from app.api.deps import get_current_user_id
from app.core.config import get_settings
from app.core.redis import get_redis_client
from app.services.notification_realtime import (
    EVENT_HEARTBEAT,
    EVENT_READY,
    ConnectionLimiter,
    consume_ticket,
    mint_ticket,
    relayable,
    user_channel,
)
from sendlo_shared.exceptions import AppException, NotFoundException, RateLimitException
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient
from sendlo_shared.responses import success_response

logger = get_logger("notification-service.realtime")

router = APIRouter()

STREAM_PATH = "/api/v1/notifications/realtime/stream"

CLOSE_DISABLED = 4404
CLOSE_UNAUTHORIZED = 4401
CLOSE_TOO_MANY = 4429
CLOSE_LIFETIME = 4408
CLOSE_SERVER_ERROR = 1011
CLOSE_TOO_BIG = 1009

# The client may send small keep-alive frames (e.g. "ping"); they are read and ignored. Anything larger is refused.
_MAX_CLIENT_FRAME_CHARS = 256

# Open sockets per user on this replica.
connection_limiter = ConnectionLimiter()


class RealtimeUnavailableException(AppException):
    status_code = 503
    error_code = "REALTIME_UNAVAILABLE"


def get_realtime_redis() -> RedisClient:
    """A dependency (not a direct call) so tests can point it at an isolated Redis."""
    return get_redis_client()


@router.post("/realtime/ticket")
async def mint_realtime_ticket(
    user_id: uuid.UUID = Depends(get_current_user_id),
    redis: RedisClient = Depends(get_realtime_redis),
) -> dict:
    settings = get_settings()
    if not settings.notifications_realtime_enabled:
        raise NotFoundException("Not found")
    limit = settings.notifications_realtime_ticket_rate_limit_per_minute
    try:
        limited = settings.enable_rate_limit and await redis.is_rate_limited(
            f"notification-realtime-ticket:user:{user_id}", limit=limit, window_seconds=60
        )
        if not limited:
            ticket = await mint_ticket(
                redis, user_id=user_id, ttl_seconds=settings.notifications_realtime_ticket_ttl_seconds
            )
    except Exception as exc:  # noqa: BLE001 - no Redis, no socket: the client keeps polling
        logger.warning("notification_realtime.ticket_unavailable", extra={"error_type": type(exc).__name__})
        raise RealtimeUnavailableException("Real-time notifications are unavailable; keep polling.") from exc
    if limited:
        raise RateLimitException(f"Too many real-time tickets. Limit is {limit} per 60s.")
    return success_response(
        data={
            "ticket": ticket,
            "expires_in": settings.notifications_realtime_ticket_ttl_seconds,
            "stream_path": STREAM_PATH,
            "heartbeat_seconds": settings.notifications_realtime_heartbeat_seconds,
        }
    )


async def _relay(websocket: WebSocket, pubsub, *, heartbeat_seconds: float, send_timeout: float) -> None:
    """Relays this user's events and sends a heartbeat after `heartbeat_seconds` of silence. Returns or raises when
    Redis or the socket fails; the caller closes the socket."""
    last_sent = time.monotonic()
    while True:
        wait = max(0.05, heartbeat_seconds - (time.monotonic() - last_sent))
        message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=wait)
        if message is not None and message.get("type") == "message":
            frame = relayable(message.get("data"))
            if frame is None:
                logger.warning("notification_realtime.dropped_unknown_message")
                continue
            await asyncio.wait_for(websocket.send_text(frame), timeout=send_timeout)
            last_sent = time.monotonic()
        elif time.monotonic() - last_sent >= heartbeat_seconds:
            await asyncio.wait_for(websocket.send_json({"event": EVENT_HEARTBEAT, "data": {}}), timeout=send_timeout)
            last_sent = time.monotonic()


async def _read_client(websocket: WebSocket) -> None:
    """The client has nothing to say on this channel; small frames are ignored. Returns when it disconnects, raises
    `ValueError` on an oversized frame."""
    while True:
        message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            return
        text = message.get("text")
        data = message.get("bytes")
        if (text is not None and len(text) > _MAX_CLIENT_FRAME_CHARS) or (
            data is not None and len(data) > _MAX_CLIENT_FRAME_CHARS
        ):
            raise ValueError("client frame too large")


async def _close_quietly(tasks: list[asyncio.Task], pubsub) -> None:
    """Stops the socket's tasks and ends its Redis subscription; never raises. The subscription never outlives its
    socket, on any exit path."""
    for task in tasks:
        task.cancel()
    for task in tasks:
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
    if pubsub is not None:
        with contextlib.suppress(Exception):
            await pubsub.unsubscribe()
        with contextlib.suppress(Exception):
            await pubsub.aclose()


@router.websocket("/realtime/stream")
async def realtime_stream(
    websocket: WebSocket,
    ticket: str | None = None,
    redis: RedisClient = Depends(get_realtime_redis),
) -> None:
    """Accepts only a valid, unused ticket, then relays the ticket owner's events until either side closes or the
    connection lifetime ends. The channel comes from the ticket alone, resolved once before `accept()`; nothing the
    client sends afterwards is read, so a socket can never receive another user's events."""
    settings = get_settings()
    if not settings.notifications_realtime_enabled:
        await websocket.close(code=CLOSE_DISABLED)
        return

    try:
        user_id = await consume_ticket(redis, ticket)
    except Exception as exc:  # noqa: BLE001 - Redis down: refuse; the client keeps polling
        logger.warning("notification_realtime.ticket_check_failed", extra={"error_type": type(exc).__name__})
        await websocket.close(code=CLOSE_SERVER_ERROR)
        return
    if user_id is None:
        await websocket.close(code=CLOSE_UNAUTHORIZED)
        return

    limit = settings.notifications_realtime_max_connections_per_user
    if not connection_limiter.try_acquire(user_id, limit):
        logger.info("notification_realtime.too_many_connections", extra={"limit": limit})
        await websocket.close(code=CLOSE_TOO_MANY)
        return

    pubsub = None
    tasks: list[asyncio.Task] = []
    try:
        try:
            pubsub = redis.client.pubsub()
            # Subscribed before accepting, so nothing published after `ready` is missed.
            await pubsub.subscribe(user_channel(user_id))
        except Exception as exc:  # noqa: BLE001
            logger.warning("notification_realtime.subscribe_failed", extra={"error_type": type(exc).__name__})
            await websocket.close(code=CLOSE_SERVER_ERROR)
            return

        await websocket.accept()
        await websocket.send_json(
            {
                "event": EVENT_READY,
                "data": {
                    "heartbeat_seconds": settings.notifications_realtime_heartbeat_seconds,
                    "max_connection_seconds": settings.notifications_realtime_max_connection_seconds,
                },
            }
        )

        relay = asyncio.create_task(
            _relay(
                websocket, pubsub,
                heartbeat_seconds=settings.notifications_realtime_heartbeat_seconds,
                send_timeout=settings.notifications_realtime_send_timeout_seconds,
            )
        )
        reader = asyncio.create_task(_read_client(websocket))
        tasks = [relay, reader]
        done, _ = await asyncio.wait(
            tasks, timeout=settings.notifications_realtime_max_connection_seconds, return_when=asyncio.FIRST_COMPLETED
        )

        if not done:
            close_code = CLOSE_LIFETIME
        elif reader in done and reader.exception() is None:
            close_code = None  # the client left
        elif reader in done:
            close_code = CLOSE_TOO_BIG
        else:
            exc = relay.exception()
            if exc is not None and not isinstance(exc, WebSocketDisconnect):
                logger.warning("notification_realtime.relay_stopped", extra={"error_type": type(exc).__name__})
            close_code = CLOSE_SERVER_ERROR
        if close_code is not None:
            with contextlib.suppress(Exception):
                await websocket.close(code=close_code)
    finally:
        # Released first, synchronously: the server may cancel this handler while it cleans up (client gone,
        # shutdown), and a missed release would lock the user out of new sockets on this replica.
        connection_limiter.release(user_id)
        # Shielded, so a cancellation cannot leave the Redis subscription open.
        await asyncio.shield(_close_quietly(tasks, pubsub))

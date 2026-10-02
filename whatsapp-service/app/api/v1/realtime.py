"""WebSocket realtime channel for the WhatsApp inbox (Phase 1D).

This is a client-facing NOTIFICATION channel only — every actual send,
history read, pagination, and mark-read action still goes through the
existing REST routes in `conversations.py`. The socket exists purely so an
already-open inbox tab learns "something changed, go refetch" without
polling; PostgreSQL (via those REST routes) remains the only source of
truth, and a client must always be able to fully reconstruct its
conversation/message state from REST alone — see `realtime_publisher`'s
module docstring for why Redis Pub/Sub itself is never treated as durable.
(Current exception: unread-count state is only ever pushed live via the
`conversation.unread_updated` event on this channel — no REST field
exposes it today, so a client that misses that push, or never opens the
socket, currently has no way to recover it from REST alone.)

Auth: neither `WebSocket` nor `EventSource` browser APIs can set a custom
`Authorization` header on the handshake, so a normal Bearer-JWT-
authenticated `POST` mints a short-lived, single-use ticket; the browser
then opens the socket with that ticket as a query parameter. The real JWT
is never put in a URL (nginx access logs, browser history, `Referer`
headers) — the ticket is opaque, expires in 30s, and is deleted on first
use, so even a leaked ticket is worthless a moment later.
"""

import asyncio
import contextlib
import secrets
import uuid

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect

from app.api.deps import get_current_user_id, get_redis_client
from app.services.realtime_publisher import user_channel
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient
from sendlo_shared.responses import success_response

logger = get_logger("whatsapp-service.realtime")

router = APIRouter()

TICKET_TTL_SECONDS = 30
_HEARTBEAT_INTERVAL_SECONDS = 15.0
_TICKET_KEY_PREFIX = "whatsapp:realtime:ticket:"
_UNAUTHORIZED_CLOSE_CODE = 4401


def _ticket_key(ticket: str) -> str:
    return f"{_TICKET_KEY_PREFIX}{ticket}"


@router.post("/whatsapp/realtime/ticket")
async def mint_realtime_ticket(
    user_id: uuid.UUID = Depends(get_current_user_id),
    redis: RedisClient = Depends(get_redis_client),
) -> dict:
    """Mints a single-use, 30s-TTL ticket scoped to the caller's own user
    id — authenticated by the existing JWT dependency exactly like every
    other route. The ticket only bridges into a protocol that can't carry
    a bearer header; it is never a parallel auth system, and it grants
    nothing beyond opening the realtime stream as this same user.
    """
    ticket = secrets.token_urlsafe(32)
    await redis.set_json(_ticket_key(ticket), {"user_id": str(user_id)}, ttl_seconds=TICKET_TTL_SECONDS)
    return success_response(data={"ticket": ticket, "expires_in": TICKET_TTL_SECONDS})


async def _relay_events(websocket: WebSocket, redis: RedisClient, user_id: uuid.UUID) -> None:
    """Subscribes to `user_id`'s channel and relays every message verbatim
    (already-serialized JSON from `realtime_publisher.publish_event`) until
    cancelled. Sends a heartbeat on idle so intermediate proxies don't
    treat the connection as dead and a half-open client is still
    detectable.
    """
    pubsub = redis.client.pubsub()
    channel = user_channel(user_id)
    try:
        await pubsub.subscribe(channel)
        # `subscribe()` sends the SUBSCRIBE command but does not consume its
        # own confirmation reply — that arrives as the next message. Without
        # discarding it here, the loop below's first `get_message()` call
        # reads that confirmation frame and (since `ignore_subscribe_messages`
        # only suppresses it for *that one call* rather than continuing to
        # wait) returns `None` immediately, firing a spurious heartbeat
        # before any real event has had a chance to arrive.
        await pubsub.get_message(timeout=_HEARTBEAT_INTERVAL_SECONDS)
        while True:
            message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=_HEARTBEAT_INTERVAL_SECONDS)
            if message is None:
                await websocket.send_json({"event": "heartbeat"})
                continue
            await websocket.send_text(message["data"])
    finally:
        # Runs on cancellation too (the disconnect-detection task winning
        # the race in `realtime_stream` cancels this one) — the
        # subscription must never outlive the connection it was opened
        # for, on any exit path.
        with contextlib.suppress(Exception):
            await pubsub.unsubscribe(channel)
            await pubsub.aclose()


async def _watch_for_disconnect(websocket: WebSocket) -> None:
    """The browser never sends anything on this channel by design (it's a
    push-only notification stream — see module docstring); this exists
    solely to await the ASGI disconnect event so cleanup runs promptly
    instead of only on the next Redis message/heartbeat tick.
    """
    while True:
        await websocket.receive_text()


@router.websocket("/whatsapp/realtime/stream")
async def realtime_stream(
    websocket: WebSocket,
    ticket: str | None = None,
    redis: RedisClient = Depends(get_redis_client),
) -> None:
    """Accepts the connection only for a valid, single-use ticket (see
    `mint_realtime_ticket`), then relays every event published to that
    user's Redis Pub/Sub channel until the client disconnects.

    User isolation is structural: the channel subscribed is resolved
    entirely from the ticket, once, before `accept()` — never from
    anything client-supplied afterwards — so there is no path by which
    this connection can ever receive another user's events.
    """
    if not ticket:
        await websocket.close(code=_UNAUTHORIZED_CLOSE_CODE)
        return

    ticket_data = await redis.get_json(_ticket_key(ticket))
    if ticket_data is None:
        await websocket.close(code=_UNAUTHORIZED_CLOSE_CODE)
        return
    # Single-use: delete immediately so this exact ticket can never be
    # replayed, even if the same value somehow leaked afterwards.
    await redis.delete(_ticket_key(ticket))

    user_id = uuid.UUID(ticket_data["user_id"])
    await websocket.accept()

    relay_task = asyncio.create_task(_relay_events(websocket, redis, user_id))
    disconnect_task = asyncio.create_task(_watch_for_disconnect(websocket))
    try:
        await asyncio.wait({relay_task, disconnect_task}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        relay_task.cancel()
        disconnect_task.cancel()
        for task in (relay_task, disconnect_task):
            with contextlib.suppress(asyncio.CancelledError, WebSocketDisconnect, RuntimeError):
                await task

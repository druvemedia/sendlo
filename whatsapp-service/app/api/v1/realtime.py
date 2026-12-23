"""WebSocket realtime channel for the WhatsApp inbox (Phase 1D).

This is a client-facing NOTIFICATION channel only — every actual send,
history read, pagination, and mark-read action still goes through the
existing REST routes in `conversations.py`. The socket exists purely so an
already-open inbox tab learns "something changed, go refetch" without
polling; PostgreSQL (via those REST routes) remains the only source of
truth, and a client must always be able to fully reconstruct its
conversation/message state from REST alone — see `realtime_publisher`'s
module docstring for why Redis Pub/Sub itself is never treated as durable.
Unread counts too: `GET /whatsapp/conversations` returns `unread_count`.

Auth: neither `WebSocket` nor `EventSource` browser APIs can set a custom
`Authorization` header on the handshake, so a normal Bearer-JWT-
authenticated `POST` mints a short-lived, single-use ticket; the browser
then opens the socket with that ticket as a query parameter. The real JWT
is never put in a URL (nginx access logs, browser history, `Referer`
headers) — the ticket is opaque, expires in 30s, and is deleted on first
use, so even a leaked ticket is worthless a moment later.

An open socket must not outlive the right to have it (WA-3). Every 15 s, and at
the moment the access token expires, the server checks again and closes with:

- 4401: the access token has expired. Mint a new ticket and reconnect.
- 4403: the account is restricted. Do not reconnect.
- 1013: restriction state is unknown for the moment. Reconnect later.

A logout does not reach this service, so a logged-out session's socket ends
with its access token (15 minutes at most).
"""

import asyncio
import contextlib
import json
import secrets
import time
import uuid

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect

import app.core.account_restriction as account_restriction
from app.api.deps import get_current_token, get_redis_client
from app.services.realtime_publisher import user_channel
from sendlo_shared.account_restrictions import RestrictionState, require_unrestricted
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient
from sendlo_shared.responses import success_response
from sendlo_shared.security import TokenPayload

logger = get_logger("whatsapp-service.realtime")

router = APIRouter()

TICKET_TTL_SECONDS = 30
_HEARTBEAT_INTERVAL_SECONDS = 15.0
_TICKET_KEY_PREFIX = "whatsapp:realtime:ticket:"
_AUTHORIZATION_CHECK_INTERVAL_SECONDS = 15.0
_UNAUTHORIZED_CLOSE_CODE = 4401
_RESTRICTED_CLOSE_CODE = 4403
_TRY_AGAIN_LATER_CLOSE_CODE = 1013


def _ticket_key(ticket: str) -> str:
    return f"{_TICKET_KEY_PREFIX}{ticket}"


@router.post("/whatsapp/realtime/ticket")
async def mint_realtime_ticket(
    token: TokenPayload = Depends(get_current_token),
    redis: RedisClient = Depends(get_redis_client),
) -> dict:
    """Mints a single-use, 30s-TTL ticket scoped to the caller's own user
    id — authenticated by the existing JWT dependency exactly like every
    other route. The ticket only bridges into a protocol that can't carry
    a bearer header; it is never a parallel auth system, and it grants
    nothing beyond opening the realtime stream as this same user, for as
    long as the access token used here is valid.
    """
    user_id = uuid.UUID(token.sub)
    await require_unrestricted(account_restriction.restriction_gate, user_id)
    ticket = secrets.token_urlsafe(32)
    await redis.set_json(
        _ticket_key(ticket),
        {"user_id": str(user_id), "expires_at": token.exp.timestamp()},
        ttl_seconds=TICKET_TTL_SECONDS,
    )
    return success_response(data={"ticket": ticket, "expires_in": TICKET_TTL_SECONDS})


async def _redeem_ticket(redis: RedisClient, ticket: str) -> tuple[uuid.UUID, float] | None:
    """`(user id, when the access token expires)`, once. GETDEL reads and deletes in one step, so of several
    connections using the same ticket at the same moment only one gets in."""
    raw = await redis.client.getdel(_ticket_key(ticket))
    try:
        data = json.loads(raw) if raw is not None else None
        return (uuid.UUID(data["user_id"]), float(data["expires_at"])) if data else None
    except (ValueError, KeyError, TypeError):  # written by a version that stored no expiry
        return None


async def _close_code(user_id: uuid.UUID, expires_at: float) -> int | None:
    """Why this user may not have the stream now, or `None` if they may."""
    if expires_at <= time.time():
        return _UNAUTHORIZED_CLOSE_CODE
    state = await account_restriction.restriction_gate.state(user_id)
    if state is RestrictionState.RESTRICTED:
        return _RESTRICTED_CLOSE_CODE
    return None if state is RestrictionState.ALLOW else _TRY_AGAIN_LATER_CLOSE_CODE


async def _wait_until_unauthorized(user_id: uuid.UUID, expires_at: float) -> int:
    while True:
        await asyncio.sleep(max(0.0, min(_AUTHORIZATION_CHECK_INTERVAL_SECONDS, expires_at - time.time())))
        code = await _close_code(user_id, expires_at)
        if code is not None:
            return code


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
    user's Redis Pub/Sub channel until the client disconnects or loses the
    right to it (see the module docstring for the close codes).

    User isolation is structural: the channel subscribed is resolved
    entirely from the ticket, once, before `accept()` — never from
    anything client-supplied afterwards — so there is no path by which
    this connection can ever receive another user's events.
    """
    if not ticket:
        await websocket.close(code=_UNAUTHORIZED_CLOSE_CODE)
        return

    redeemed = await _redeem_ticket(redis, ticket)
    if redeemed is None:
        await websocket.close(code=_UNAUTHORIZED_CLOSE_CODE)
        return
    user_id, expires_at = redeemed
    close_code = await _close_code(user_id, expires_at)
    if close_code is not None:
        await websocket.close(code=close_code)
        return
    await websocket.accept()

    relay_task = asyncio.create_task(_relay_events(websocket, redis, user_id))
    disconnect_task = asyncio.create_task(_watch_for_disconnect(websocket))
    authorization_task = asyncio.create_task(_wait_until_unauthorized(user_id, expires_at))
    tasks = (relay_task, disconnect_task, authorization_task)
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if authorization_task.done() and not disconnect_task.done():
            close_code = authorization_task.result()
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, WebSocketDisconnect, RuntimeError):
                await task
    if close_code is not None:
        logger.info("whatsapp_realtime.closed", extra={"user_id": str(user_id), "close_code": close_code})
        with contextlib.suppress(RuntimeError):  # the client left at the same moment
            await websocket.close(code=close_code)

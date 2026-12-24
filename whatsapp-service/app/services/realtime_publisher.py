"""Best-effort Redis Pub/Sub fan-out to the WhatsApp realtime WebSocket
channel (Phase 1D).

This is purely a "something changed, go look" signal to whichever
whatsapp-service replica currently holds an open WebSocket for the given
user (see `app/api/v1/realtime.py`) — it is never the source of truth.
Redis Pub/Sub has no persistence or replay: a message published with no
live subscriber is dropped silently and permanently. PostgreSQL (already
committed by the caller *before* this is ever invoked — see every call
site in `ConversationService`) remains the only place this data durably
lives. A failure here must never roll back or fail an already-successful
database write, which is why every call is wrapped and only ever logged,
never re-raised.
"""

import json
import uuid
from typing import Any

from sendlo_shared.logging import get_logger
from sendlo_shared.logging.privacy import stored_error_text
from sendlo_shared.redis import RedisClient

logger = get_logger("whatsapp-service.realtime")


def user_channel(user_id: uuid.UUID) -> str:
    """The one channel a given user's open WebSocket connection(s)
    subscribe to (see `app/api/v1/realtime.py::_relay_events`) — scoped
    per-user so isolation is structural (which channel is subscribed),
    not an application-level filter that a future bug could bypass.
    """
    return f"whatsapp:events:user:{user_id}"


async def publish_event(
    redis_client: RedisClient, *, user_id: uuid.UUID, event_type: str, data: dict[str, Any]
) -> None:
    """Publish one realtime event to `user_id`'s channel. Must be called
    only after the corresponding database transaction has committed —
    never before, since a rolled-back write must never produce a "this
    happened" notification.
    """
    try:
        await redis_client.client.publish(
            user_channel(user_id), json.dumps({"event": event_type, "data": data})
        )
    except Exception as exc:  # noqa: BLE001 - best-effort, must never fail an already-persisted write
        logger.warning(
            "whatsapp_realtime.publish_failed",
            extra={"user_id": str(user_id), "event_type": event_type, "error": stored_error_text(exc)},
        )

"""Limits on how many replies may be queued (WA-2, audit S-6).

Without them one stolen session or a client stuck in a loop could queue
unlimited messages and damage the customer's WhatsApp quality rating. These
are abuse ceilings, not plan quotas.
"""

import asyncio
import uuid

from redis.exceptions import RedisError

from app.core.config import get_settings
from sendlo_shared.exceptions import RateLimitException
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient

logger = get_logger("whatsapp-service.send_limits")

_MINUTE = 60
_DAY = 24 * 60 * 60
_REDIS_TIMEOUT_SECONDS = 2.0


async def enforce_send_limits(
    redis_client: RedisClient, *, user_id: uuid.UUID, conversation_id: uuid.UUID, phone_number_id: str
) -> None:
    """Count one new send and raise `RateLimitException` (HTTP 429) if any limit is passed.

    Call it only for a new send, never for a retry with an idempotency key
    that already has a row. If Redis is unavailable the send is allowed: the
    limit protects against abuse, and a Redis outage must not stop support
    teams from replying.
    """
    settings = get_settings()
    limits = (
        ("conversation", str(conversation_id), settings.whatsapp_send_limit_per_conversation_per_minute, _MINUTE),
        ("user", str(user_id), settings.whatsapp_send_limit_per_user_per_minute, _MINUTE),
        ("number", phone_number_id, settings.whatsapp_send_limit_per_number_per_day, _DAY),
    )
    for scope, identifier, limit, window_seconds in limits:
        if limit == 0:
            continue
        try:
            limited = await asyncio.wait_for(
                redis_client.is_rate_limited(
                    f"whatsapp_send:{scope}:{identifier}", limit=limit, window_seconds=window_seconds
                ),
                _REDIS_TIMEOUT_SECONDS,
            )
        except (RedisError, OSError) as exc:
            logger.warning("whatsapp_send.limits_unavailable", extra={"exception_type": type(exc).__name__})
            return
        if limited:
            logger.warning(
                "whatsapp_send.rate_limited",
                extra={"scope": scope, "user_id": str(user_id), "conversation_id": str(conversation_id)},
            )
            period = "minute" if window_seconds == _MINUTE else "day"
            raise RateLimitException(f"Too many messages. The limit is {limit} per {period} for each {scope}.")

"""Three-tier Meta API rate limiting: per-app (global), per-page (Instagram
account), per-creator (user). Built on `RedisClient.is_rate_limited`
(already in shared-lib, a fixed-window counter) rather than a new token-
bucket implementation — Meta's own documented limits are themselves
per-hour windows, so a fixed window is a faithful-enough model without
inventing a second rate-limiting primitive alongside the one already proven
in auth-service's login/register endpoints.

Checked app -> page -> creator, short-circuiting on the first exceeded
tier: each check increments its own counter as a side effect (there's no
"peek without consuming" mode), so stopping early avoids burning
per-page/per-creator quota on a request that was already going to be
rejected by the more-shared app-level limit.
"""

import uuid

from app.core.config import Settings
from sendlo_shared.redis import RedisClient

_WINDOW_SECONDS = 60 * 60  # Meta's own published limits are per-hour.


class MetaRateLimiter:
    def __init__(self, redis_client: RedisClient, *, settings: Settings) -> None:
        self._redis = redis_client
        self._settings = settings

    async def is_rate_limited(self, *, instagram_account_id: uuid.UUID, user_id: uuid.UUID) -> bool:
        if await self._redis.is_rate_limited(
            "meta:app", limit=self._settings.meta_rate_limit_per_app_per_hour, window_seconds=_WINDOW_SECONDS
        ):
            return True
        if await self._redis.is_rate_limited(
            f"meta:page:{instagram_account_id}",
            limit=self._settings.meta_rate_limit_per_page_per_hour,
            window_seconds=_WINDOW_SECONDS,
        ):
            return True
        return await self._redis.is_rate_limited(
            f"meta:creator:{user_id}",
            limit=self._settings.meta_rate_limit_per_creator_per_hour,
            window_seconds=_WINDOW_SECONDS,
        )

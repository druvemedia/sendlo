"""Redis-backed rate limiting dependency shared by every service.

Usage in a service's router:

    limiter = build_rate_limit_dependency(redis_client, limit=5, window_seconds=60)

    @router.post("/login", dependencies=[Depends(limiter)])
    ...
"""

from fastapi import Request

from sendlo_shared.exceptions import RateLimitException
from sendlo_shared.redis import RedisClient


def build_rate_limit_dependency(
    redis_client: RedisClient, *, limit: int, window_seconds: int, scope: str = "global"
):
    """Return a FastAPI dependency that rate-limits by client IP within `scope`."""

    async def rate_limit(request: Request) -> None:
        client_ip = request.client.host if request.client else "unknown"
        identifier = f"{scope}:{client_ip}"
        if await redis_client.is_rate_limited(
            identifier, limit=limit, window_seconds=window_seconds
        ):
            raise RateLimitException(
                f"Too many requests. Limit is {limit} per {window_seconds}s."
            )

    return rate_limit

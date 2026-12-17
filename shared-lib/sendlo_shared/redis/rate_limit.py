"""Redis-backed rate limiting dependency shared by every service.

Usage in a service's router:

    limiter = build_rate_limit_dependency(redis_client, limit=5, window_seconds=60)

    @router.post("/login", dependencies=[Depends(limiter)])
    ...
"""

import ipaddress

from fastapi import Request

from sendlo_shared.exceptions import RateLimitException
from sendlo_shared.redis import RedisClient


def rate_limit_ip_key(ip_address: str) -> str:
    """The key an IP address is rate-limited under. An IPv6 customer is
    normally given a whole /64, so limiting single IPv6 addresses would let
    one client rotate past any limit; the /64 is the unit instead."""
    try:
        parsed = ipaddress.ip_address(ip_address)
    except ValueError:
        return ip_address
    if parsed.version == 6:
        if parsed.ipv4_mapped is not None:
            return str(parsed.ipv4_mapped)
        return str(ipaddress.ip_network((parsed, 64), strict=False))
    return str(parsed)


def build_rate_limit_dependency(
    redis_client: RedisClient, *, limit: int, window_seconds: int, scope: str = "global"
):
    """Return a FastAPI dependency that rate-limits by client IP within `scope`."""

    async def rate_limit(request: Request) -> None:
        client_ip = rate_limit_ip_key(request.client.host) if request.client else "unknown"
        identifier = f"{scope}:{client_ip}"
        if await redis_client.is_rate_limited(
            identifier, limit=limit, window_seconds=window_seconds
        ):
            raise RateLimitException(
                f"Too many requests. Limit is {limit} per {window_seconds}s."
            )

    return rate_limit

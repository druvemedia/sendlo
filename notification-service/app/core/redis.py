"""Unified Notifications Phase 0: Redis, used only to rate-limit device-token
registration. The connection pool is created lazily, so the workers (which
never rate-limit) open no Redis connection."""

from app.core.config import get_settings
from sendlo_shared.redis import RedisClient

_redis_client: RedisClient | None = None


def get_redis_client() -> RedisClient:
    global _redis_client
    if _redis_client is None:
        _redis_client = RedisClient(get_settings().redis_url)
    return _redis_client

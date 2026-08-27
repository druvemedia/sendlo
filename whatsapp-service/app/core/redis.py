"""whatsapp-service's Redis client singleton (rate limiting only, in Phase 1A)."""

from app.core.config import get_settings
from sendlo_shared.redis import RedisClient

settings = get_settings()

redis_client = RedisClient(settings.redis_url)

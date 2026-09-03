"""review-service's Redis client singleton (IP rate limiting only, in RC-1)."""

from app.core.config import get_settings
from sendlo_shared.redis import RedisClient

settings = get_settings()

redis_client = RedisClient(settings.redis_url)

"""payment-service's Redis client singleton (checkout/webhook idempotency,
checkout rate limiting)."""

from app.core.config import get_settings
from sendlo_shared.redis import RedisClient

settings = get_settings()

redis_client = RedisClient(settings.redis_url)

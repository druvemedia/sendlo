"""usage-service's Redis client singleton. Not used for the enforcement
gate itself (that lives entirely in the producing services via
`sendlo_shared.usage.check_and_consume`) — reserved for this service's own
concerns (rate limiting on its future creator-facing read API, health
checks)."""

from app.core.config import get_settings
from sendlo_shared.redis import RedisClient

settings = get_settings()

redis_client = RedisClient(settings.redis_url)

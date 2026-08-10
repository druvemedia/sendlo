"""analytics-service's RabbitMQ client + event consumer singleton.

`event_consumer` is what `app/workers/event_consumer_worker.py` uses to
ingest every domain event this service subscribes to into `raw_events`,
with Redis-backed idempotency built in. analytics-service never publishes
domain events of its own — it is a pure consumer.
"""

from app.core.config import get_settings
from app.core.redis import redis_client
from sendlo_shared.event_bus import EventConsumer
from sendlo_shared.rabbitmq import RabbitMQClient

settings = get_settings()

rabbitmq_client = RabbitMQClient(settings.rabbitmq_url)
event_consumer = EventConsumer(rabbitmq_client, redis_client=redis_client)

"""instagram-service's RabbitMQ client + event publisher/consumer singletons.

`event_publisher` is used for `InstagramAccountConnectedEvent` (OAuth) and
`DMSentEvent` (delivery outcomes). `event_consumer` is what the Milestone 8
`automation_matched_consumer` worker uses to receive `AutomationMatchedEvent`,
with Redis-backed idempotency built in.
"""

from app.core.config import get_settings
from app.core.redis import redis_client
from sendlo_shared.event_bus import EventConsumer, EventPublisher
from sendlo_shared.rabbitmq import RabbitMQClient

settings = get_settings()

rabbitmq_client = RabbitMQClient(settings.rabbitmq_url)
event_publisher = EventPublisher(rabbitmq_client)
event_consumer = EventConsumer(rabbitmq_client, redis_client=redis_client)

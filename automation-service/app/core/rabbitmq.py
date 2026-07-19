"""automation-service's RabbitMQ client + event consumer/publisher singletons.

`event_consumer` is what the comment consumer worker uses to receive
`CommentReceivedEvent`, with Redis-backed idempotency built in.
`event_publisher` is what Milestone 7's `ActionExecutor` uses to publish
`AutomationMatchedEvent` once a comment matches a rule.
"""

from app.core.config import get_settings
from app.core.redis import redis_client
from sendlo_shared.event_bus import EventConsumer, EventPublisher
from sendlo_shared.rabbitmq import RabbitMQClient

settings = get_settings()

rabbitmq_client = RabbitMQClient(settings.rabbitmq_url)
event_consumer = EventConsumer(rabbitmq_client, redis_client=redis_client)
event_publisher = EventPublisher(rabbitmq_client)

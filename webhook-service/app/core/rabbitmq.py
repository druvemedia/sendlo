"""webhook-service's RabbitMQ client + event publisher singletons.

`event_publisher` is what the Milestone 6 outbox worker uses to publish
`CommentReceivedEvent` once an event's payload has been resolved to a
Sendlo account.
"""

from app.core.config import get_settings
from sendlo_shared.event_bus import EventPublisher
from sendlo_shared.rabbitmq import RabbitMQClient

settings = get_settings()

rabbitmq_client = RabbitMQClient(settings.rabbitmq_url)
event_publisher = EventPublisher(rabbitmq_client)

"""payment-service's RabbitMQ client + event publisher singletons.

`event_publisher` is what `payment_outbox_worker` uses to publish the
Milestone 11 payment/subscription events once a stored webhook row has
been resolved into a domain-level transition. payment-service never
consumes events — it only publishes (see the plan's "no automation-service
changes" decision).
"""

from app.core.config import get_settings
from sendlo_shared.event_bus import EventPublisher
from sendlo_shared.rabbitmq import RabbitMQClient

settings = get_settings()

rabbitmq_client = RabbitMQClient(settings.rabbitmq_url)
event_publisher = EventPublisher(rabbitmq_client)

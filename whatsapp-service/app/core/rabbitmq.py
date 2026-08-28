"""whatsapp-service's RabbitMQ client + event consumer singleton.

`event_consumer` is what `app/workers/whatsapp_inbound_consumer.py` uses to
receive `WhatsAppMessageReceivedEvent`, with Redis-backed idempotency built
in. No `event_publisher` yet — nothing in this phase publishes anything
(outbound sending, which would need one, is a later phase).
"""

from app.core.config import get_settings
from app.core.redis import redis_client
from sendlo_shared.event_bus import EventConsumer
from sendlo_shared.rabbitmq import RabbitMQClient

settings = get_settings()

rabbitmq_client = RabbitMQClient(settings.rabbitmq_url)
event_consumer = EventConsumer(rabbitmq_client, redis_client=redis_client)

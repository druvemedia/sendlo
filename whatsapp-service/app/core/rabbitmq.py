"""whatsapp-service's RabbitMQ client + event consumer singleton.

`event_consumer` is what `app/workers/whatsapp_inbound_consumer.py` uses to
receive `WhatsAppMessageReceivedEvent`. It deliberately has no Redis client: `EventConsumer`'s
Redis marker is claimed before the handler runs and kept for 7 days, so a crash (or a Redis failure) in between
would make the redelivered message look already processed and lose it. Both handlers are idempotent in the database
instead (`wa_message_id` is unique; statuses only move forward), which also lets messages be stored while Redis is
down. No `event_publisher` yet — nothing in this phase publishes anything
(outbound sending, which would need one, is a later phase).
"""

from app.core.config import get_settings
from sendlo_shared.event_bus import EventConsumer
from sendlo_shared.rabbitmq import RabbitMQClient

settings = get_settings()

rabbitmq_client = RabbitMQClient(settings.rabbitmq_url)
event_consumer = EventConsumer(rabbitmq_client)

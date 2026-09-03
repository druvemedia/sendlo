"""review-service's RabbitMQ client + typed event publisher singleton.

Used ONLY by `app/workers/review_event_publisher.py` — the API process
opens no RabbitMQ connection and publishes nothing inline. Every `review.*`
event is written to the `review.review_outbox` table inside the same
transaction as the domain change, and this publisher drains that outbox
from a separate worker process (same pattern as webhook-service /
payment-service), so the owner-facing dashboard never depends on RabbitMQ
being reachable at request time.
"""

from app.core.config import get_settings
from sendlo_shared.event_bus import EventPublisher
from sendlo_shared.rabbitmq import RabbitMQClient

settings = get_settings()

rabbitmq_client = RabbitMQClient(settings.rabbitmq_url)
event_publisher = EventPublisher(rabbitmq_client)

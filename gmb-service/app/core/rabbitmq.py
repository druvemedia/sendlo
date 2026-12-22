"""gmb-service's RabbitMQ client + event publisher singleton.

Used by `app/workers/review_sync_worker.py` and (Unified Notifications Phase 1)
`app/workers/gmb_event_publisher.py`, which publishes the outbox rows other processes write.
Originally used only by `app/workers/review_sync_worker.py` — the API
process publishes nothing yet (every Phase 1/2 write endpoint is plain
request/response), so `main.py` deliberately does not connect/close this;
only the worker's own `run_forever()` does.
"""

from app.core.config import get_settings
from sendlo_shared.event_bus import EventPublisher
from sendlo_shared.rabbitmq import RabbitMQClient

settings = get_settings()

rabbitmq_client = RabbitMQClient(settings.rabbitmq_url)
event_publisher = EventPublisher(rabbitmq_client)

"""notification-service's RabbitMQ client + event consumer singleton.

Notification Platform project, Gate 3 will give `notification-event-
consumer` its real rule-matching handler; Gate 1 only wires the connection
so the worker container can start, connect, declare its DLQ, and bind its
queue.

Constructed with `redis_client=None` — the same reasoning usage-service's
own `core/rabbitmq.py` already documents: `EventConsumer`'s optional
idempotency pre-check keys purely off `event_id` with no queue/consumer
qualifier (`event_processed:{event_id}`), a global key on the one shared
Redis instance. Several events this consumer binds to already have at
least one other independent consumer racing for that same key (e.g.
`workflow_step.failed`/`payment.succeeded`/etc. are already consumed by
analytics-service's raw-event ingestion) — opting in here would risk this
consumer silently losing that race and never creating a delivery row at
all, rather than protecting against anything. The real idempotency
guarantee for this service is the DB-level partial unique index on
`notification_deliveries` (see that model's docstring), which is a
complete, sufficient defense against this consumer's own redelivery
duplicates on its own queue.
"""

from app.core.config import get_settings
from sendlo_shared.event_bus import EventConsumer
from sendlo_shared.rabbitmq import RabbitMQClient

settings = get_settings()

rabbitmq_client = RabbitMQClient(settings.rabbitmq_url)
event_consumer = EventConsumer(rabbitmq_client, redis_client=None)

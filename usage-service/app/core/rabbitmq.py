"""usage-service's RabbitMQ client + event consumer singleton.

Usage & Limits Tracking, Phase 7: `event_consumer` is what
`usage_event_consumer` uses to receive `AutomationMatchedEvent`/`DMSentEvent`/
`PublicReplySentEvent` and turn each into durable `UsageLedger` rows. This
service never publishes a domain event of its own (nothing downstream
consumes usage-service's own state changes yet), so unlike every other
service's `core/rabbitmq.py` there is no `event_publisher` singleton here.

Deliberately constructed with `redis_client=None` — `EventConsumer`'s
optional idempotency pre-check keys purely off `event_id` with no
queue/consumer qualifier (`event_processed:{event_id}`), which is a global
key on the one Redis instance every service shares. `AutomationMatchedEvent`/
`DMSentEvent` already have at least one OTHER independent consumer each
(instagram-service's own intake consumer, analytics-service's raw-event
ingestion) racing to claim that same key for the same event_id — opting
into it here would risk this consumer silently losing that race and never
recording a ledger row at all, rather than protecting against anything.
`UsageLedgerRepository.record_if_not_duplicate`'s own `(event_id, metric)`
unique constraint is a complete, sufficient defense against this consumer's
own redelivery duplicates on its own queue - no Redis pre-check needed for
correctness, only (skipped) as a minor redundant-write optimization.
"""

from app.core.config import get_settings
from sendlo_shared.event_bus import EventConsumer
from sendlo_shared.rabbitmq import RabbitMQClient

settings = get_settings()

rabbitmq_client = RabbitMQClient(settings.rabbitmq_url)
event_consumer = EventConsumer(rabbitmq_client, redis_client=None)

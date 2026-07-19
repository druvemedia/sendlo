"""RabbitMQ topology constants shared between publishers and consumers.

Individual queue names (e.g. `automation-service.comment_events`) stay
service-specific config (see each service's `COMMENT_EVENTS_QUEUE` setting),
but the exchange name must be identical for every publisher/consumer pair,
so it lives here rather than being duplicated per service.
"""

DEFAULT_EVENTS_EXCHANGE = "sendlo.events"

# One shared dead-letter exchange for every consumer queue. A consumer
# queue that wants dead-lettering declares itself with
# `x-dead-letter-exchange: DEFAULT_DEAD_LETTER_EXCHANGE` and binds its own
# `<queue_name>.dlq` here — see `sendlo_shared.rabbitmq.dead_letter_queue_arguments`.
DEFAULT_DEAD_LETTER_EXCHANGE = "sendlo.dlx"

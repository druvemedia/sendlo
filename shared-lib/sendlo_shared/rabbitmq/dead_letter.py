"""Dead-letter queue helpers shared by every consumer.

A consumer that wants a DLQ needs three things: its own queue declared with
`x-dead-letter-exchange` pointing at the shared DLX, a routing key for the
dead-lettered copy, and the DLQ itself bound to that DLX/routing key so
dead-lettered messages land somewhere durable and inspectable rather than
being silently dropped. This bundles that setup so each service doesn't
reinvent the queue-argument dict and binding calls.
"""

from sendlo_shared.constants import DEFAULT_DEAD_LETTER_EXCHANGE
from sendlo_shared.rabbitmq.client import RabbitMQClient


def dead_letter_queue_arguments(*, dead_letter_routing_key: str) -> dict:
    """Queue arguments for `RabbitMQClient.consume(queue_arguments=...)`."""
    return {
        "x-dead-letter-exchange": DEFAULT_DEAD_LETTER_EXCHANGE,
        "x-dead-letter-routing-key": dead_letter_routing_key,
    }


async def declare_dead_letter_queue(
    client: RabbitMQClient, *, queue_name: str, routing_key: str
) -> None:
    """Declare `<queue_name>.dlq`, bound to the shared DLX under `routing_key`.

    Call this once at startup alongside the main queue's `consume()` call —
    without it, RabbitMQ would still route dead-lettered messages to the DLX,
    but with no queue bound there they'd have nowhere to land.
    """
    dlx = await client.declare_exchange(DEFAULT_DEAD_LETTER_EXCHANGE)
    dlq = await client.declare_queue(f"{queue_name}.dlq", durable=True)
    await dlq.bind(dlx, routing_key=routing_key)


async def get_dead_letter_queue_depth(client: RabbitMQClient, *, queue_name: str) -> int:
    """Read-only depth check for `<queue_name>.dlq` — safe to call
    periodically as an observability signal.

    Re-declares the queue with the exact same arguments
    `declare_dead_letter_queue` used (`durable=True`, no extra arguments) —
    since the queue already exists with matching parameters by the time
    anything calls this, the declare is a no-op confirmation, not a mutation,
    and returns the broker's current `message_count` for it. Deliberately
    NOT a passive declare: a passive declare against a queue that doesn't
    exist yet is a channel-fatal AMQP error, which would take down the
    single shared channel this client's real consumer/publisher also use —
    an ordinary re-declare with matching parameters can't fail that way.
    """
    dlq = await client.declare_queue(f"{queue_name}.dlq", durable=True)
    return dlq.declaration_result.message_count

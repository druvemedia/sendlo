"""Opt-in bounded retry for a consumer, built from per-delay "waiting room" queues.

A consumer that passes a `RetryPolicy` to `RabbitMQClient.consume` gets, for each delay, a durable queue
`<queue>.retry.<ms>` with that TTL and no consumer. A message whose handler failed transiently is copied there
(persistent, broker-confirmed) and the original is acked; when the TTL expires RabbitMQ dead-letters the copy back to
the main queue. The attempt number travels in a header, so the wait survives a consumer or broker restart and the
number of attempts is bounded. A permanent failure, or the last failed attempt, is rejected exactly as without a
policy, i.e. to the queue's dead-letter queue.

One queue per delay (rather than a TTL per message) because RabbitMQ only expires messages at the head of a queue: a
long wait would hold up every shorter one behind it.

Delivery stays at-least-once: a crash between the copy and the ack leaves both, so handlers must be idempotent.

The main queue's own arguments are never touched — changing them on an existing queue is a broker error.
"""

from collections.abc import Callable
from dataclasses import dataclass

ATTEMPT_HEADER = "x-sendlo-attempt"
LAST_ERROR_HEADER = "x-sendlo-last-error"


@dataclass(frozen=True)
class RetryPolicy:
    """`delays_seconds[n]` is the wait after failed attempt n+1, so there are `len(delays_seconds) + 1` attempts.
    `is_transient` decides whether an exception is worth another attempt at all."""

    delays_seconds: tuple[float, ...]
    is_transient: Callable[[BaseException], bool]

    def __post_init__(self) -> None:
        if not self.delays_seconds or any(delay <= 0 for delay in self.delays_seconds):
            raise ValueError("RetryPolicy needs at least one delay, all positive")


def failed_attempts(headers: dict | None) -> int:
    """How many attempts already failed for a message with these headers. Unreadable values count as 0."""
    value = (headers or {}).get(ATTEMPT_HEADER)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def retry_queue_name(queue_name: str, delay_seconds: float) -> str:
    return f"{queue_name}.retry.{int(delay_seconds * 1000)}"


def retry_queue_arguments(queue_name: str, delay_seconds: float) -> dict:
    return {
        "x-message-ttl": int(delay_seconds * 1000),
        # The default exchange routes by queue name: straight back to the main queue and nowhere else, so another
        # consumer of the same event never sees the retried copy.
        "x-dead-letter-exchange": "",
        "x-dead-letter-routing-key": queue_name,
    }

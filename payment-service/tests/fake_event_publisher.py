"""A stand-in for `sendlo_shared.event_bus.EventPublisher` — records what
would have been published without needing a real RabbitMQ connection, for
service-level tests that care about orchestration logic (was the right
event published, with the right fields), not the wire protocol (covered
separately by the worker/E2E tests against a real broker).
"""

from sendlo_shared.event_bus import BaseEvent


class FakeEventPublisher:
    def __init__(self) -> None:
        self.published: list[BaseEvent] = []

    async def publish(self, event: BaseEvent) -> None:
        self.published.append(event)


class FailingEventPublisher:
    """Simulates a publish failure (e.g. RabbitMQ unreachable)."""

    async def publish(self, event: BaseEvent) -> None:
        raise ConnectionError("simulated broker failure")

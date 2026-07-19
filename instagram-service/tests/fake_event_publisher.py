"""A stand-in for `sendlo_shared.event_bus.EventPublisher` for `DeliveryManager`
tests that care about what would have been published (and in what order
relative to the DB write), not the RabbitMQ wire protocol — that's covered
separately by the live E2E worker test.
"""

from sendlo_shared.event_bus import BaseEvent


class FakeEventPublisher:
    def __init__(self) -> None:
        self.published: list[BaseEvent] = []

    async def publish(self, event: BaseEvent) -> None:
        self.published.append(event)

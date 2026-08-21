"""A stand-in for `sendlo_shared.event_bus.EventPublisher` for
`ReviewSyncService` tests that care about what would have been published,
not the RabbitMQ wire protocol. Mirrors instagram-service's
`tests/fake_event_publisher.py`.
"""

from sendlo_shared.event_bus import BaseEvent


class FakeEventPublisher:
    def __init__(self) -> None:
        self.published: list[BaseEvent] = []

    async def publish(self, event: BaseEvent) -> None:
        self.published.append(event)

"""auth-service's RabbitMQ client + event publisher singletons.

`event_publisher` is what `AuthService` uses to publish `UserRegisteredEvent`/
`UserLoggedInEvent` — nothing consumes them yet, but the wiring is real, not
a stub: `rabbitmq_client.connect()` happens in `main.py`'s lifespan, and a
publish failure here would raise like any other dependency failure.
"""

from app.core.config import get_settings
from sendlo_shared.event_bus import EventPublisher
from sendlo_shared.rabbitmq import RabbitMQClient

settings = get_settings()

rabbitmq_client = RabbitMQClient(settings.rabbitmq_url)
event_publisher = EventPublisher(rabbitmq_client)

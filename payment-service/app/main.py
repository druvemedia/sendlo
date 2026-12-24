"""payment-service entrypoint.

Responsible for the synchronous API surface (plans, checkout, subscription
management, payment/invoice history) and durably recording Razorpay
webhooks. Unlike webhook-service, this process DOES connect to RabbitMQ
directly (same reasoning as auth-service's `main.py`): `SubscriptionService`
publishes `SubscriptionCreatedEvent`/`SubscriptionCancelledEvent` (etc.)
synchronously from API-triggered actions (checkout, immediate cancel) where
Razorpay confirms in the same request-response cycle — those are not
webhook-driven, so there's no outbox row for a worker to publish from.
Webhook-driven transitions still only ever get published by
`payment_outbox_worker`.
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.router import api_router
from app.core.config import get_settings
from app.core.rabbitmq import rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from sendlo_shared.app_factory import create_app
from sendlo_shared.logging import configure_logging

settings = get_settings()
configure_logging(settings.service_name, settings.log_level, protect_credentials=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await rabbitmq_client.connect()
    yield
    await rabbitmq_client.close()
    await redis_client.close()
    await database.dispose()


async def health_check() -> dict[str, bool]:
    return {
        "database": await database.check_connection(),
        "redis": await redis_client.check_connection(),
        "rabbitmq": await rabbitmq_client.check_connection(),
    }


app = create_app(
    settings=settings,
    api_router=api_router,
    health_check=health_check,
    lifespan=lifespan,
)

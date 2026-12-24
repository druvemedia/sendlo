"""automation-service entrypoint.

Owns automation rule CRUD and the keyword-matching worker that consumes
comment events from RabbitMQ and triggers DMs via instagram-service. Never
sends DMs directly from a webhook.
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
    # Milestone 3: POST /automation/{id}/workflow publishes
    # WorkflowPublishedEvent synchronously from a request handler (unlike
    # AutomationMatchedEvent, which only ever flows out of the
    # comment_consumer worker process, which connects rabbitmq_client
    # itself in run_forever()) — the API process now needs its own
    # connection too, same as instagram-service's OAuth callback already does.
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

"""automation-service entrypoint.

Owns automation rule CRUD and the keyword-matching worker that consumes
comment events from RabbitMQ and triggers DMs via instagram-service. Never
sends DMs directly from a webhook.
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.router import api_router
from app.core.config import get_settings
from app.core.redis import redis_client
from app.db.session import database
from sendlo_shared.app_factory import create_app
from sendlo_shared.logging import configure_logging

settings = get_settings()
configure_logging(settings.service_name, settings.log_level)


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    await redis_client.close()
    await database.dispose()


async def health_check() -> dict[str, bool]:
    return {
        "database": await database.check_connection(),
        "redis": await redis_client.check_connection(),
    }


app = create_app(
    settings=settings,
    api_router=api_router,
    health_check=health_check,
    lifespan=lifespan,
)

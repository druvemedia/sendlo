"""instagram-service entrypoint.

Owns all Meta/Instagram Graph API interaction: OAuth connect/callback,
access token storage/refresh, and sending DMs. This logic must never be
duplicated in or exposed directly to other services.
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.router import api_router
from app.core.config import get_settings
from app.core.graph_client import graph_client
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
    await graph_client.close()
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

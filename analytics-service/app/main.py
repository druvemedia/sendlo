"""analytics-service entrypoint.

Serves the read APIs only (`GET /api/v1/analytics/*`,
`GET /api/v1/platform-analytics/*`, `POST /api/v1/analytics/events`).
Ingestion (RabbitMQ -> raw_events) and aggregation (raw_events -> daily
metrics) are separate worker processes — see
`app/workers/event_consumer_worker.py` / `app/workers/aggregation_worker.py`
— same "API process never does slow background work" separation every
other service in this repo already follows.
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
configure_logging(settings.service_name, settings.log_level, protect_credentials=True)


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

"""review-service entrypoint (Review Collector, RC-1).

Owns the `review` schema: businesses, business context (owner + super-admin
provenance, versioned), locations, campaigns (opaque public token), and the
public review-session + rating flow. No RabbitMQ connection is opened here —
`review.*` events are written to a transactional outbox and published by the
separate `app/workers/review_event_publisher.py` process. No Google API, no
AI provider (see `app/services/ai/`), no questionnaire engine yet.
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

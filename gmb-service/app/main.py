"""gmb-service entrypoint.

Phase 1 scope: Google OAuth connect/callback, access/refresh token storage,
Business Profile account/location discovery, and admin-managed business
context + automation settings CRUD. Review sync, AI generation, validation,
and publishing are Phase 2+ — see docs/GMB_REVIEW_AUTOMATION_ARCHITECTURE.md.

No RabbitMQ wiring yet: nothing in this phase publishes or consumes events
(Phase 1 is pure request/response CRUD), so there's no queue connection to
open/close here — added when Phase 2's review-sync-worker needs one.
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.deps import google_client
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
    await google_client.close()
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

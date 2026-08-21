"""gmb-service entrypoint.

Phase 1: Google OAuth connect/callback, access/refresh token storage,
Business Profile account/location discovery, and admin-managed business
context + automation settings CRUD.

Phase 2 adds review read APIs (`GET /gmb/locations/{id}/reviews`, `GET
/gmb/reviews/{id}`) and the manual-sync trigger — all still plain
request/response against this service's own database, so this API
process still has no RabbitMQ connection to open/close here. The actual
review synchronization and `gmb.review.discovered` publishing happen in
the separate `review-sync-worker` process (see
`app/workers/review_sync_worker.py`), not here — a slow/misbehaving
Google call there must never affect this API's OAuth/CRUD endpoints.
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.router import api_router
from app.core.google_client import google_client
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

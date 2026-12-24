"""usage-service entrypoint.

Usage & Limits Tracking, Phase 4 (scaffold — no traffic yet). Owns the
durable usage ledger + billing-period bookkeeping only (`usage.usage_periods`/
`usage.usage_ledger`); the actual enforcement gate lives in shared-lib and
is called directly by automation-service/instagram-service against the
shared Redis instance, never through this service. See
`app/core/config.py`'s module docstring for the full boundary.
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

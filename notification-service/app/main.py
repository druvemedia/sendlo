"""notification-service entrypoint.

Notification Platform project, Gate 1 (scaffold — no traffic yet). Owns
the `notification` Postgres schema only; see `app/core/config.py`'s
module docstring for scope and `docs/NOTIFICATION_PLATFORM_
IMPLEMENTATION_PLAN.md` for the full architecture.
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.router import api_router
from app.core.config import get_settings
from app.db.session import database
from sendlo_shared.app_factory import create_app
from sendlo_shared.logging import configure_logging

settings = get_settings()
configure_logging(settings.service_name, settings.log_level, protect_credentials=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    await database.dispose()


async def health_check() -> dict[str, bool]:
    return {"database": await database.check_connection()}


app = create_app(
    settings=settings,
    api_router=api_router,
    health_check=health_check,
    lifespan=lifespan,
)

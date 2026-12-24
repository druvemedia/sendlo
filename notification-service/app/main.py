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
from sendlo_shared.logging import configure_logging, get_logger

settings = get_settings()
configure_logging(settings.service_name, settings.log_level, protect_credentials=True)

if settings.push_requested_without_session_check:
    # M-A Phase 1: push stays off until DEVICE_REGISTRATION_SESSION_CHECK_ENABLED is on too (`push_delivery_enabled`).
    get_logger("notification-service.main").error(
        "push_switch_misconfigured",
        extra={"reason": "NOTIFICATIONS_PUSH_ENABLED is on but DEVICE_REGISTRATION_SESSION_CHECK_ENABLED is off; push stays off"},
    )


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

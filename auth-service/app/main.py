"""auth-service entrypoint.

Responsible for user registration, login, JWT issuance/refresh, and exposing
the authenticated user's profile. See module docstring in each layer
(api/core/services/repositories) for details.
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.router import api_router
from app.api.deps import otp_service
from app.core.config import get_settings
from app.core.external_clients import apple_identity_client, avatar_service, google_oauth_client, sms_sender
from app.core.rabbitmq import rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from app.services.session_revocation_events import verify_session_event_outbox
from sendlo_shared.app_factory import create_app
from sendlo_shared.logging import configure_logging, get_logger

settings = get_settings()
configure_logging(settings.service_name, settings.log_level, protect_credentials=True)
logger = get_logger("auth-service.startup")


async def check_session_event_outbox() -> None:
    """M-A Phase 2: with SESSION_REVOCATION_EVENTS_ENABLED on, every revocation writes `auth.session_event_outbox`
    in its own transaction. Without the table (migration b9e2d7c4a1f8 not run) logout, refresh-token reuse,
    "sign out everywhere", suspension and deletion would all fail and roll back, so the service refuses to start
    instead of accepting traffic. Switch off: nothing is checked, behaviour unchanged."""
    if not get_settings().session_revocation_events_enabled:
        return
    try:
        async with database.engine.connect() as connection:
            await verify_session_event_outbox(connection)
    except Exception as exc:
        logger.critical("auth.session_event_outbox_unavailable", extra={"error_type": type(exc).__name__})
        raise


@asynccontextmanager
async def lifespan(app: FastAPI):
    await check_session_event_outbox()  # before anything else: no traffic without the outbox the switch needs
    await rabbitmq_client.connect()
    yield
    # Codes still being sent in the background need Redis and the SMS client.
    await otp_service.drain()
    await rabbitmq_client.close()
    await redis_client.close()
    await sms_sender.close()
    await google_oauth_client.close()
    await apple_identity_client.close()
    await avatar_service.close()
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

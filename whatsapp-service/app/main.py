"""whatsapp-service entrypoint.

Phase 1A: manual WhatsApp Business account connection (System User access
token + WABA id + phone_number_id, pasted in directly — no Embedded Signup
yet) and credential validation against the WhatsApp Cloud API. No RabbitMQ
connection is opened here — this phase publishes no events and consumes
none; webhook ingestion stays centralized in webhook-service, and the
inbox/message API is a later phase.
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.router import api_router
from app.core.config import get_settings
from app.core.redis import redis_client
from app.core.whatsapp_client import whatsapp_client
from app.db.session import database
from sendlo_shared.app_factory import create_app
from sendlo_shared.logging import configure_logging

settings = get_settings()
configure_logging(settings.service_name, settings.log_level)


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    await redis_client.close()
    await whatsapp_client.close()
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

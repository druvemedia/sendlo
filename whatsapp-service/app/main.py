"""whatsapp-service entrypoint.

Manual WhatsApp Business account connection (Phase 1A), authenticated
inbox/manual-reply API (Phase 1C), and the admin-scoped user-purge route
(Phase 1C). No RabbitMQ connection is opened here — the API process
publishes/consumes nothing itself; see `app/workers/whatsapp_inbound_consumer.py`
for the separate consumer process. Webhook ingestion stays centralized in
webhook-service, never here.
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from app.api.router import api_router
from app.core.config import get_settings
from app.core.redis import redis_client
from app.core.whatsapp_client import whatsapp_client
from app.db.session import database
from app.services.readiness import check_components
from sendlo_shared.app_factory import create_app
from sendlo_shared.logging import configure_logging
from sendlo_shared.responses import success_response

settings = get_settings()
configure_logging(settings.service_name, settings.log_level, protect_credentials=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    await redis_client.close()
    await whatsapp_client.close()
    await database.dispose()


async def health_check() -> dict[str, bool]:
    """Shown by `/health`, which always answers 200 (every service's container probe relies on that)."""
    return await check_components(database, redis_client)


app = create_app(
    settings=settings,
    api_router=api_router,
    health_check=health_check,
    lifespan=lifespan,
)


@app.get("/health/live", tags=["health"])
async def liveness() -> dict:
    """The process answers. Says nothing about its dependencies, so an outage elsewhere never restarts it."""
    return success_response(data={"status": "alive"})


@app.get("/health/ready", tags=["health"])
async def readiness() -> JSONResponse:
    """200 only if sending and receiving messages can work: database, Redis, schema revision and both workers."""
    components = await check_components(database, redis_client)
    ready = all(components.values())
    body = success_response(
        message="ready" if ready else "not ready",
        data={
            "status": "ready" if ready else "not_ready",
            "components": {name: "healthy" if ok else "unhealthy" for name, ok in components.items()},
        },
    )
    return JSONResponse({**body, "success": ready}, status_code=200 if ready else 503)

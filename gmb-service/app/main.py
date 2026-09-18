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
from app.services.ai.post_provider_config import has_usable_provider as post_has_usable_provider
from app.services.ai.provider_config import has_usable_provider
from sendlo_shared.app_factory import create_app
from sendlo_shared.logging import configure_logging, get_logger

settings = get_settings()
configure_logging(settings.service_name, settings.log_level)
logger = get_logger("gmb-service.health")


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    await redis_client.close()
    await google_client.close()
    await database.dispose()


async def _ai_generation_ready() -> bool:
    """AI-COMMON-3: CONFIGURATION READINESS ONLY — is there a usable
    reply-generation path? True when running the built-in `template`
    generator, or when `GMB_REPLY_AI_PROVIDER` names a real provider with
    its matching `GMB_*_API_KEY` present. ZERO network calls — never a
    paid provider request. Mirrors review-service's own
    `_ai_generation_ready` exactly."""
    try:
        if settings.gmb_reply_ai_provider == "template":
            return True
        return has_usable_provider(settings)
    except Exception as exc:  # noqa: BLE001 - a health check must never raise
        logger.warning("ai_health_check_failed", extra={"error_type": type(exc).__name__})
        return False


async def _post_ai_generation_ready() -> bool:
    """AI-COMMON-4: same configuration-readiness-only contract as
    `_ai_generation_ready`, for post generation's own independent
    provider/model seam (`GMB_POST_AI_PROVIDER`)."""
    try:
        if settings.gmb_post_ai_provider == "template":
            return True
        return post_has_usable_provider(settings)
    except Exception as exc:  # noqa: BLE001 - a health check must never raise
        logger.warning("post_ai_health_check_failed", extra={"error_type": type(exc).__name__})
        return False


async def health_check() -> dict[str, bool]:
    return {
        "database": await database.check_connection(),
        "redis": await redis_client.check_connection(),
        "ai_generation": await _ai_generation_ready(),
        "post_ai_generation": await _post_ai_generation_ready(),
    }


app = create_app(
    settings=settings,
    api_router=api_router,
    health_check=health_check,
    lifespan=lifespan,
)

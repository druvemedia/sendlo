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

from app.api.deps import get_outbox_health_monitor
from app.api.router import api_router
from app.core.google_client import google_client
from app.core.config import get_settings
from app.core.redis import redis_client
from app.db.session import database
from app.services.ai.remote_provider_config import shared_provider_config_cache
from app.services.fix.resource_key import ResourceKeyConfigError, check_resource_key_config_at_startup
from sendlo_shared.app_factory import create_app
from app.core.log_privacy import configure_gmb_logging
from sendlo_shared.logging import get_logger

settings = get_settings()
configure_gmb_logging(settings.service_name, settings.log_level)
logger = get_logger("gmb-service.health")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # GMB-AUTOFIX M2.1: with GMB_FIX_ENABLED or GMB_SERVICES_FIX_ENABLED on, the dedicated resource-key secret must
    # be complete and consistent, or the API does not start (fail closed; nothing has been opened yet). With both
    # flags off nothing is required. The error names a reason code, never a secret.
    try:
        check_resource_key_config_at_startup(settings)
    except ResourceKeyConfigError as exc:
        logger.critical("gmb_fix.resource_key_config_invalid", extra={"reason": exc.code})
        raise
    # AI-COMMON-5: best-effort warm-up so `peek_usable` (used by the
    # zero-network-call health check above) has something to report on
    # the very first request rather than always reading "cold" until the
    # first AI generation request happens to warm it. Startup must never
    # block on or fail because of Review Service being unreachable.
    try:
        await shared_provider_config_cache.get_raw_chain()
    except Exception as exc:  # noqa: BLE001 - startup must never fail on this
        logger.warning(
            "provider_config_cache_warmup_failed", extra={"error_type": type(exc).__name__}
        )
    yield
    await redis_client.close()
    await google_client.close()
    await database.dispose()


async def _ai_generation_ready() -> bool:
    """AI-COMMON-3/5: CONFIGURATION READINESS ONLY — is there a usable
    reply-generation path? True when running the built-in `template`
    generator, or when Review Service's cached effective chain has at
    least one enabled provider with a matching local `GMB_*_API_KEY`.
    ZERO network calls — health checks must never depend on Review
    Service being reachable at request time, and never trigger a paid
    provider request. `peek_usable` only inspects whatever is already in
    the shared cache; on a cold cache (nothing fetched yet) it reports
    `False` until the first successful lazy/background fetch, and (FIX-A)
    also reports `False` once the cached chain has exceeded
    `REVIEW_SERVICE_CONFIG_MAX_STALE_SECONDS` — the same bound
    `get_raw_chain` itself enforces before refusing to serve a too-stale
    chain. Mirrors review-service's own `_ai_generation_ready` in spirit,
    not mechanism."""
    try:
        if settings.gmb_reply_ai_provider in ("template", "none"):
            return settings.gmb_reply_ai_provider == "template"
        return shared_provider_config_cache.peek_usable(settings)
    except Exception as exc:  # noqa: BLE001 - a health check must never raise
        logger.warning("ai_health_check_failed", extra={"error_type": type(exc).__name__})
        return False


async def _post_ai_generation_ready() -> bool:
    """AI-COMMON-4/5: same configuration-readiness-only contract as
    `_ai_generation_ready`, for post generation's own independent
    provider/model seam (`GMB_POST_AI_PROVIDER`)."""
    try:
        if settings.gmb_post_ai_provider in ("template", "none"):
            return settings.gmb_post_ai_provider == "template"
        return shared_provider_config_cache.peek_usable(settings)
    except Exception as exc:  # noqa: BLE001 - a health check must never raise
        logger.warning("post_ai_health_check_failed", extra={"error_type": type(exc).__name__})
        return False


async def _outbox_publishing_healthy() -> bool:
    """Unified Notifications Phase 1.1: is gmb's event outbox draining and its publisher alive?
    One cached boolean here (this endpoint is public as `/gmb/health`); the detail is on the
    internal `GET /api/v1/internal/gmb/event-outbox/health`. Never raises."""
    try:
        return await get_outbox_health_monitor().is_healthy()
    except Exception as exc:  # noqa: BLE001 - a health check must never raise
        logger.warning("outbox_health_check_failed", extra={"error_type": type(exc).__name__})
        return False


async def health_check() -> dict[str, bool]:
    return {
        "database": await database.check_connection(),
        "redis": await redis_client.check_connection(),
        "ai_generation": await _ai_generation_ready(),
        "post_ai_generation": await _post_ai_generation_ready(),
        "outbox_publishing": await _outbox_publishing_healthy(),
    }


app = create_app(
    settings=settings,
    api_router=api_router,
    health_check=health_check,
    lifespan=lifespan,
)

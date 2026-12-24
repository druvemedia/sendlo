"""review-service entrypoint (Review Collector, RC-1).

Owns the `review` schema: businesses, business context (owner + super-admin
provenance, versioned), locations, campaigns (opaque public token), and the
public review-session + rating flow. No RabbitMQ connection is opened here —
`review.*` events are written to a transactional outbox and published by the
separate `app/workers/review_event_publisher.py` process. No Google API, no
AI provider (see `app/services/ai/`), no questionnaire engine yet.
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.router import api_router
from app.core.config import get_settings
from app.core.redis import redis_client
from app.db.session import database
from app.repositories.ai_provider_config_repository import AIProviderConfigRepository
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.services.ai.provider_factory import has_usable_provider
from sendlo_shared.app_factory import create_app
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.utils import utcnow

settings = get_settings()
configure_logging(settings.service_name, settings.log_level, protect_credentials=True)
logger = get_logger(f"{settings.service_name}.main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    await redis_client.close()
    await database.dispose()


async def _outbox_publishing_healthy() -> bool:
    """RC-9: a permanently-FAILED `review_outbox` row, or a PENDING row
    stuck far longer than any normal retry/backoff cycle, previously had
    no aggregated signal — only per-row logs. Folded into the existing
    `/health` dependency dict rather than a new endpoint. Any failure to
    even compute this (e.g. Postgres unreachable — already reflected by
    "database" below) is reported as unhealthy, never raised, matching
    `database.check_connection` / `redis_client.check_connection`."""
    try:
        async with database.session_scope() as session:
            outbox_repo = ReviewOutboxRepository(session)
            failed_count = await outbox_repo.count_failed()
            oldest_pending_age = await outbox_repo.oldest_pending_age_seconds(now=utcnow())
    except Exception as exc:  # noqa: BLE001 - a health check must never raise
        logger.warning("outbox_health_check_failed", extra={"error_type": type(exc).__name__})
        return False

    within_failed_threshold = failed_count < settings.outbox_failed_alert_threshold
    # No PENDING row at all is unambiguously healthy, not merely "unknown".
    within_staleness = (
        oldest_pending_age is None or oldest_pending_age < settings.outbox_stale_pending_seconds
    )
    return within_failed_threshold and within_staleness


async def _ai_generation_ready() -> bool:
    """AI-1: CONFIGURATION READINESS ONLY — is there a usable generation
    path? True when either capability runs the built-in `template`
    generator, or at least one enabled `ai_provider_configs` row has its
    `REVIEW_*_API_KEY` present. ZERO network calls — never a paid provider
    request. Any failure computing this is reported not-ready, never raised.
    This does NOT mean a provider API was successfully reached."""
    try:
        if settings.ai_provider == "template" or settings.questionnaire_ai_provider == "template":
            return True
        async with database.session_scope() as session:
            enabled = await AIProviderConfigRepository(session).list_enabled()
        return has_usable_provider(settings, enabled)
    except Exception as exc:  # noqa: BLE001 - a health check must never raise
        logger.warning("ai_health_check_failed", extra={"error_type": type(exc).__name__})
        return False


async def health_check() -> dict[str, bool]:
    return {
        "database": await database.check_connection(),
        "redis": await redis_client.check_connection(),
        "outbox_publishing": await _outbox_publishing_healthy(),
        "ai_generation": await _ai_generation_ready(),
    }


app = create_app(
    settings=settings,
    api_router=api_router,
    health_check=health_check,
    lifespan=lifespan,
)

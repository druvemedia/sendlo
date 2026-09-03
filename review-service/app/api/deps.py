"""FastAPI dependency wiring for review-service's routes."""

import uuid

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.redis import redis_client
from app.db.session import get_db
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.business_repository import BusinessRepository
from app.repositories.campaign_repository import CampaignRepository
from app.repositories.location_repository import LocationRepository
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.repositories.review_session_repository import ReviewSessionRepository
from app.services.business_context_service import BusinessContextService
from app.services.business_service import BusinessService
from app.services.campaign_service import CampaignService
from app.services.collector_service import CollectorService
from app.services.location_service import LocationService
from sendlo_shared.redis import build_rate_limit_dependency
from sendlo_shared.security import build_admin_service_auth_dependency, build_current_user_id_dependency

settings = get_settings()


# ----------------------------------------------------------------------
# Auth
# ----------------------------------------------------------------------
_get_current_user_id_str = build_current_user_id_dependency(
    secret_key=settings.jwt_secret_key,
    algorithm=settings.jwt_algorithm,
    issuer=settings.jwt_issuer,
    audience=settings.jwt_audience,
)


async def get_current_user_id(user_id: str = Depends(_get_current_user_id_str)) -> uuid.UUID:
    return uuid.UUID(user_id)


get_admin_service_caller = build_admin_service_auth_dependency(
    expected_credential=settings.admin_service_credential
)


# ----------------------------------------------------------------------
# Services
# ----------------------------------------------------------------------
def get_business_service(db: AsyncSession = Depends(get_db)) -> BusinessService:
    return BusinessService(business_repo=BusinessRepository(db))


def get_location_service(db: AsyncSession = Depends(get_db)) -> LocationService:
    return LocationService(
        business_repo=BusinessRepository(db),
        location_repo=LocationRepository(db),
    )


def get_campaign_service(db: AsyncSession = Depends(get_db)) -> CampaignService:
    return CampaignService(
        settings=settings,
        business_repo=BusinessRepository(db),
        location_repo=LocationRepository(db),
        campaign_repo=CampaignRepository(db),
    )


def get_business_context_service(db: AsyncSession = Depends(get_db)) -> BusinessContextService:
    return BusinessContextService(
        business_repo=BusinessRepository(db),
        context_repo=BusinessContextRepository(db),
    )


def get_collector_service(db: AsyncSession = Depends(get_db)) -> CollectorService:
    return CollectorService(
        settings=settings,
        campaign_repo=CampaignRepository(db),
        location_repo=LocationRepository(db),
        business_repo=BusinessRepository(db),
        session_repo=ReviewSessionRepository(db),
        outbox_repo=ReviewOutboxRepository(db),
    )


# ----------------------------------------------------------------------
# Public-surface IP rate limits (fixed-window, per client IP)
# ----------------------------------------------------------------------
public_landing_rate_limit = build_rate_limit_dependency(
    redis_client,
    limit=settings.public_landing_rate_limit_per_minute,
    window_seconds=60,
    scope="review-public-landing",
)
session_create_rate_limit = build_rate_limit_dependency(
    redis_client,
    limit=settings.session_create_rate_limit_per_minute,
    window_seconds=60,
    scope="review-session-create",
)
rating_rate_limit = build_rate_limit_dependency(
    redis_client,
    limit=settings.rating_rate_limit_per_minute,
    window_seconds=60,
    scope="review-rating",
)

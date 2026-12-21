"""FastAPI dependency wiring for review-service's routes."""

import uuid

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.external_clients import business_image_service
from app.services.admin_purge_service import AdminPurgeService
from app.core.redis import redis_client
from app.db.session import get_db
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.business_repository import BusinessRepository
from app.repositories.business_service_repository import BusinessServiceRepository
from app.repositories.campaign_repository import CampaignRepository
from app.repositories.analytics_repository import AnalyticsRepository
from app.repositories.catalog_repository import CatalogRepository
from app.repositories.generated_review_repository import GeneratedReviewRepository
from app.repositories.location_repository import LocationRepository
from app.repositories.qr_summary_repository import QrSummaryRepository
from app.repositories.private_feedback_repository import PrivateFeedbackRepository
from app.repositories.review_collection_repository import ReviewCollectionRepository
from app.repositories.review_handoff_repository import ReviewHandoffRepository
from app.repositories.review_inbox_repository import ReviewInboxRepository
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.repositories.review_session_repository import ReviewSessionRepository
from app.repositories.ai_image_provider_config_repository import AIImageProviderConfigRepository
from app.repositories.ai_provider_config_repository import AIProviderConfigRepository
from app.repositories.questionnaire_generation_attempt_repository import (
    QuestionnaireGenerationAttemptRepository,
)
from app.repositories.session_questionnaire_repository import SessionQuestionnaireRepository
from app.services.ai.factory import get_questionnaire_generator, get_review_generator
from app.services.ai_image_provider_config_service import AIImageProviderConfigService
from app.services.ai_provider_config_service import AIProviderConfigService
from app.services.analytics_service import AnalyticsService
from app.services.business_context_service import BusinessContextService
from app.services.business_service import BusinessService
from app.services.business_service_offering_service import BusinessServiceOfferingService
from app.services.campaign_service import CampaignService
from app.services.catalog_service import CatalogService
from app.services.collector_service import CollectorService
from app.services.completion_service import CompletionService
from app.services.gmb_client import GmbServiceClient
from app.services.location_service import LocationService
from app.services.qr_summary_service import QrSummaryService
from app.services.questionnaire_draft_service import QuestionnaireDraftService
from app.services.questionnaire_service import QuestionnaireService
from app.services.review_generation_service import ReviewGenerationService
from app.services.review_handoff_service import HandoffService
from app.services.review_inbox_service import ReviewInboxService
from sendlo_shared.redis import build_rate_limit_dependency
import app.core.account_restriction as account_restriction
from sendlo_shared.account_restrictions import require_unrestricted
from sendlo_shared.security import (
    build_admin_service_auth_dependency,
    build_current_user_id_dependency,
    build_service_auth_dependency,
)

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


async def get_unrestricted_user_id(user_id: uuid.UUID = Depends(get_current_user_id)) -> uuid.UUID:
    """H1 / M-A (2026-11-24): `get_current_user_id` for routes that create or change user-owned records or trigger an
    external action. A restricted account (open deletion request, locked by a manual hard delete, or deleted within
    auth-service's tombstone window) -> 403 `ACCOUNT_RESTRICTED`; unknown restriction state -> 503 (fail closed).
    Read-only routes and cleanup routes keep `get_current_user_id`."""
    await require_unrestricted(account_restriction.restriction_gate, user_id)
    return user_id


get_admin_service_caller = build_admin_service_auth_dependency(
    expected_credential=settings.admin_service_credential
)

# AI-COMMON-5: plain internal peer-service read (no acting-admin concept) —
# reuses the SAME shared ADMIN_SERVICE_CREDENTIAL as the platform's one
# "internal caller, not the public internet" credential, per
# `build_service_auth_dependency`'s own docstring and auth-service's
# `get_service_caller` precedent (`GET /internal/users/{id}/contact-info`).
get_service_caller = build_service_auth_dependency(
    expected_credential=settings.admin_service_credential
)


# ----------------------------------------------------------------------
# Services
# ----------------------------------------------------------------------
def get_business_service(db: AsyncSession = Depends(get_db)) -> BusinessService:
    return BusinessService(
        business_repo=BusinessRepository(db),
        catalog_repo=CatalogRepository(db),
        image_service=business_image_service,
    )


def get_location_service(db: AsyncSession = Depends(get_db)) -> LocationService:
    return LocationService(
        business_repo=BusinessRepository(db),
        location_repo=LocationRepository(db),
    )


def get_gmb_service_client() -> GmbServiceClient:
    return GmbServiceClient(settings)


def get_qr_summary_service(db: AsyncSession = Depends(get_db)) -> QrSummaryService:
    """Task 16: QR results over all of the owner's businesses."""
    return QrSummaryService(repo=QrSummaryRepository(db))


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


def get_catalog_service(db: AsyncSession = Depends(get_db)) -> CatalogService:
    return CatalogService(
        catalog_repo=CatalogRepository(db), outbox_repo=ReviewOutboxRepository(db)
    )


async def get_questionnaire_draft_service(
    db: AsyncSession = Depends(get_db),
) -> QuestionnaireDraftService:
    return QuestionnaireDraftService(
        settings=settings,
        session=db,
        business_repo=BusinessRepository(db),
        catalog_repo=CatalogRepository(db),
        context_repo=BusinessContextRepository(db),
        outbox_repo=ReviewOutboxRepository(db),
        attempt_repo=QuestionnaireGenerationAttemptRepository(db),
        generator=await get_questionnaire_generator(db, settings),
    )


def get_business_service_offering_service(
    db: AsyncSession = Depends(get_db),
) -> BusinessServiceOfferingService:
    return BusinessServiceOfferingService(
        business_repo=BusinessRepository(db),
        catalog_repo=CatalogRepository(db),
        offering_repo=BusinessServiceRepository(db),
    )


def get_questionnaire_service(db: AsyncSession = Depends(get_db)) -> QuestionnaireService:
    return QuestionnaireService(
        settings=settings,
        campaign_repo=CampaignRepository(db),
        location_repo=LocationRepository(db),
        business_repo=BusinessRepository(db),
        session_repo=ReviewSessionRepository(db),
        outbox_repo=ReviewOutboxRepository(db),
        catalog_repo=CatalogRepository(db),
        offering_repo=BusinessServiceRepository(db),
        session_q_repo=SessionQuestionnaireRepository(db),
    )


def get_completion_service(db: AsyncSession = Depends(get_db)) -> CompletionService:
    return CompletionService(
        settings=settings,
        session=db,
        campaign_repo=CampaignRepository(db),
        location_repo=LocationRepository(db),
        business_repo=BusinessRepository(db),
        session_repo=ReviewSessionRepository(db),
        outbox_repo=ReviewOutboxRepository(db),
        session_q_repo=SessionQuestionnaireRepository(db),
        catalog_repo=CatalogRepository(db),
        private_feedback_repo=PrivateFeedbackRepository(db),
        review_collection_repo=ReviewCollectionRepository(db),
    )


async def get_review_generation_service(
    db: AsyncSession = Depends(get_db),
) -> ReviewGenerationService:
    return ReviewGenerationService(
        settings=settings,
        session=db,
        redis=redis_client,
        campaign_repo=CampaignRepository(db),
        location_repo=LocationRepository(db),
        business_repo=BusinessRepository(db),
        session_repo=ReviewSessionRepository(db),
        outbox_repo=ReviewOutboxRepository(db),
        session_q_repo=SessionQuestionnaireRepository(db),
        catalog_repo=CatalogRepository(db),
        context_repo=BusinessContextRepository(db),
        review_collection_repo=ReviewCollectionRepository(db),
        generated_review_repo=GeneratedReviewRepository(db),
        generator=await get_review_generator(db, settings),
    )


def get_ai_provider_config_service(
    db: AsyncSession = Depends(get_db),
) -> AIProviderConfigService:
    return AIProviderConfigService(config_repo=AIProviderConfigRepository(db))


def get_ai_image_provider_config_service(
    db: AsyncSession = Depends(get_db),
) -> AIImageProviderConfigService:
    return AIImageProviderConfigService(config_repo=AIImageProviderConfigRepository(db))


def get_analytics_service(db: AsyncSession = Depends(get_db)) -> AnalyticsService:
    return AnalyticsService(
        settings=settings,
        business_repo=BusinessRepository(db),
        analytics_repo=AnalyticsRepository(db),
    )


def get_review_inbox_service(db: AsyncSession = Depends(get_db)) -> ReviewInboxService:
    return ReviewInboxService(
        business_repo=BusinessRepository(db),
        analytics_repo=AnalyticsRepository(db),
        inbox_repo=ReviewInboxRepository(db),
        generated_review_repo=GeneratedReviewRepository(db),
        handoff_repo=ReviewHandoffRepository(db),
        session_q_repo=SessionQuestionnaireRepository(db),
    )


def get_review_handoff_service(db: AsyncSession = Depends(get_db)) -> HandoffService:
    return HandoffService(
        settings=settings,
        campaign_repo=CampaignRepository(db),
        location_repo=LocationRepository(db),
        business_repo=BusinessRepository(db),
        session_repo=ReviewSessionRepository(db),
        outbox_repo=ReviewOutboxRepository(db),
        review_collection_repo=ReviewCollectionRepository(db),
        generated_review_repo=GeneratedReviewRepository(db),
        handoff_repo=ReviewHandoffRepository(db),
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
# GAP-6: GET /{public_token}/session.
session_read_rate_limit = build_rate_limit_dependency(
    redis_client,
    limit=settings.session_read_rate_limit_per_minute,
    window_seconds=60,
    scope="review-session-read",
)
questionnaire_rate_limit = build_rate_limit_dependency(
    redis_client,
    limit=settings.questionnaire_rate_limit_per_minute,
    window_seconds=60,
    scope="review-questionnaire",
)
completion_rate_limit = build_rate_limit_dependency(
    redis_client,
    limit=settings.completion_rate_limit_per_minute,
    window_seconds=60,
    scope="review-completion",
)
generation_rate_limit = build_rate_limit_dependency(
    redis_client,
    limit=settings.review_generation_rate_limit_per_minute,
    window_seconds=60,
    scope="review-generation",
)
handoff_rate_limit = build_rate_limit_dependency(
    redis_client,
    limit=settings.review_handoff_rate_limit_per_minute,
    window_seconds=60,
    scope="review-handoff",
)

# ----------------------------------------------------------------------
# Owner console — business branding image uploads. Same shape as
# auth-service's `avatar_rate_limit` (per-client-IP, hourly window).
# ----------------------------------------------------------------------
business_image_upload_rate_limit = build_rate_limit_dependency(
    redis_client,
    limit=settings.business_image_rate_limit_per_hour,
    window_seconds=3600,
    scope="review-business-image-upload",
)


def get_admin_purge_service(db: AsyncSession = Depends(get_db)) -> AdminPurgeService:
    """Sendlo V1.1 account-deletion saga steps (D6: stop collection, retain history)."""
    return AdminPurgeService(session=db)

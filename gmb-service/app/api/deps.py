"""FastAPI dependency wiring for gmb-service's routes."""

import uuid

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.account_restriction import require_unrestricted
from app.core.config import get_settings
from app.core.google_client import google_client
from app.services.admin_purge_service import AdminPurgeService
from sendlo_shared.security import build_admin_service_auth_dependency, build_service_auth_dependency
from app.core.redis import redis_client
from app.db.session import get_db
from app.repositories.automation_settings_repository import AutomationSettingsRepository
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_audit_action_repository import GmbAuditActionRepository
from app.repositories.gmb_audit_repository import GmbAuditRepository
from app.repositories.gmb_audit_schedule_repository import GmbAuditScheduleRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_location_photo_repository import GmbLocationPhotoRepository
from app.repositories.gmb_owner_service_repository import GmbOwnerServiceRepository
from app.repositories.gmb_post_generation_attempt_repository import (
    GmbPostGenerationAttemptRepository,
)
from app.repositories.gmb_post_schedule_repository import GmbPostScheduleRepository
from app.repositories.gmb_post_series_repository import GmbPostSeriesRepository
from app.repositories.gmb_reply_generation_attempt_repository import (
    GmbReplyGenerationAttemptRepository,
)
from app.repositories.gmb_review_repository import GmbReviewRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.repositories.post_automation_consent_repository import GmbPostAutomationConsentRepository
from app.repositories.reply_automation_consent_repository import GmbReplyAutomationConsentRepository
from app.services.ai.factory import get_reply_generator
from app.services.ai.post_factory import get_post_generator
from app.services.automation_settings_service import AutomationSettingsService
from app.services.business_context_service import BusinessContextService
from app.services.gmb_audit_action_service import GmbAuditActionService
from app.services.gmb_audit_schedule_service import GmbAuditScheduleService
from app.services.gmb_audit_service import GmbAuditService
from app.services.gmb_logo_service import GmbLogoService
from app.services.gmb_post_generation_service import GmbPostGenerationService
from app.services.gmb_owner_service_service import GmbOwnerServiceService
from app.services.gmb_post_image_service import GmbPostImageService
from app.services.image.image_storage import MinioPostImageStore
from app.services.gmb_post_publishing_service import GmbPostPublishingService
from app.services.gmb_post_schedule_service import GmbPostScheduleService
from app.services.gmb_post_series_service import GmbPostSeriesService
from app.services.gmb_reply_generation_service import GmbReplyGenerationService
from app.services.image.photo_storage import LocationPhotoStore
from app.services.location_photo_service import GmbLocationPhotoService
from app.services.location_service import LocationService
from app.services.oauth_service import GmbOAuthService
from app.services.gmb_post_publication_verification import GmbPostPublicationVerificationService
from app.services.post_automation_service import PostAutomationService
from app.services.reply_automation_consent_service import GmbReplyConsentService
from app.services.review_query_service import ReviewQueryService
from sendlo_shared.security import build_current_user_id_dependency

settings = get_settings()


def get_oauth_service(db: AsyncSession = Depends(get_db)) -> GmbOAuthService:
    return GmbOAuthService(
        settings=settings,
        oauth_state_repo=OAuthStateRepository(db),
        gmb_account_repo=GmbAccountRepository(db),
        google_client=google_client,
    )


def get_location_service(db: AsyncSession = Depends(get_db)) -> LocationService:
    return LocationService(
        settings=settings,
        gmb_account_repo=GmbAccountRepository(db),
        gmb_location_repo=GmbLocationRepository(db),
        google_client=google_client,
        oauth_service=get_oauth_service(db),
    )


def get_business_context_service(db: AsyncSession = Depends(get_db)) -> BusinessContextService:
    return BusinessContextService(
        location_repo=GmbLocationRepository(db),
        context_repo=BusinessContextRepository(db),
    )


def get_owner_service_service(db: AsyncSession = Depends(get_db)) -> GmbOwnerServiceService:
    """GMB-11G: the owner service catalog (Sendlo-owned; never written to Google)."""
    return GmbOwnerServiceService(
        db=db,
        settings=settings,
        location_repo=GmbLocationRepository(db),
        owner_repo=GmbOwnerServiceRepository(db),
    )


def get_automation_settings_service(db: AsyncSession = Depends(get_db)) -> AutomationSettingsService:
    return AutomationSettingsService(
        location_repo=GmbLocationRepository(db),
        settings_repo=AutomationSettingsRepository(db),
        db=db,
    )


def get_post_automation_service(db: AsyncSession = Depends(get_db)) -> PostAutomationService:
    """GMB-12H-2: post automation consent + mode (separate from reply consent)."""
    return PostAutomationService(
        db=db,
        settings=settings,
        location_repo=GmbLocationRepository(db),
        settings_repo=AutomationSettingsRepository(db),
        consent_repo=GmbPostAutomationConsentRepository(db),
    )


def get_reply_consent_service(db: AsyncSession = Depends(get_db)) -> GmbReplyConsentService:
    return GmbReplyConsentService(
        location_repo=GmbLocationRepository(db),
        settings_repo=AutomationSettingsRepository(db),
        consent_repo=GmbReplyAutomationConsentRepository(db),
    )


def get_review_query_service(db: AsyncSession = Depends(get_db)) -> ReviewQueryService:
    return ReviewQueryService(
        location_repo=GmbLocationRepository(db),
        review_repo=GmbReviewRepository(db),
        account_repo=GmbAccountRepository(db),
        # GMB-9H: batched current-reply-attempt lookups for the list/detail
        # review endpoints — see `ReviewQueryService`'s own module docstring.
        attempt_repo=GmbReplyGenerationAttemptRepository(db),
    )


async def get_reply_generation_service(
    db: AsyncSession = Depends(get_db),
) -> GmbReplyGenerationService:
    # AI-COMMON-5: get_reply_generator is now async — it may read Review
    # Service's provider chain (via the shared TTL cache) to build the
    # real-provider router. See app/services/ai/provider_config.py.
    return GmbReplyGenerationService(
        db=db,
        settings=settings,
        redis_client=redis_client,
        location_repo=GmbLocationRepository(db),
        review_repo=GmbReviewRepository(db),
        context_repo=BusinessContextRepository(db),
        automation_repo=AutomationSettingsRepository(db),
        attempt_repo=GmbReplyGenerationAttemptRepository(db),
        # GMB-5: publish()'s own dependencies — same OAuth/Google-client
        # wiring `get_location_service` already uses, no second instance.
        account_repo=GmbAccountRepository(db),
        oauth_service=get_oauth_service(db),
        google_client=google_client,
        generator=await get_reply_generator(settings),
        # GMB-9F: read-only for the owner-facing HTTP flow (`get_status`
        # never reads it either) — required by the constructor because
        # `automate_review` (never invoked over HTTP) needs it.
        consent_repo=GmbReplyAutomationConsentRepository(db),
    )


_post_image_store: MinioPostImageStore | None = None


def _get_post_image_store() -> MinioPostImageStore:
    """Lazily-created process singleton (the MinIO client constructor only
    builds an HTTP pool; it does not connect). Shared by post-image generation
    and logo upload — one client for both buckets."""
    global _post_image_store
    if _post_image_store is None:
        _post_image_store = MinioPostImageStore(settings)
    return _post_image_store


def _get_post_image_service(db: AsyncSession) -> GmbPostImageService | None:
    """GMB-10D: `None` while `GMB_POST_IMAGE_MODE=off` (the default) — no
    storage client is even constructed and nothing about generation changes.
    GMB-12C: `defer_remote=True` — in `remote` mode the request only queues the
    image (the post-series worker runs it), so it never waits on a provider."""
    if settings.gmb_post_image_mode == "off":
        return None
    return GmbPostImageService(
        db=db, settings=settings, store=_get_post_image_store(), redis_client=redis_client, defer_remote=True
    )


def get_logo_service(db: AsyncSession = Depends(get_db)) -> GmbLogoService:
    """GMB-10D.2: available regardless of `GMB_POST_IMAGE_MODE` — an owner can
    upload a logo before image generation is ever enabled."""
    return GmbLogoService(
        db=db,
        settings=settings,
        location_repo=GmbLocationRepository(db),
        context_repo=BusinessContextRepository(db),
        store=_get_post_image_store(),
    )


_location_photo_store: LocationPhotoStore | None = None


def _get_location_photo_store() -> LocationPhotoStore:
    """GMB-PHOTOS-1: lazily-created process singleton for the PRIVATE photo bucket
    (its own MinIO client; never the thumbnail/logo store)."""
    global _location_photo_store
    if _location_photo_store is None:
        _location_photo_store = LocationPhotoStore(settings)
    return _location_photo_store


def get_location_photo_service(db: AsyncSession = Depends(get_db)) -> GmbLocationPhotoService:
    return GmbLocationPhotoService(
        db=db,
        settings=settings,
        location_repo=GmbLocationRepository(db),
        account_repo=GmbAccountRepository(db),
        photo_repo=GmbLocationPhotoRepository(db),
        store=_get_location_photo_store(),
        oauth_service=get_oauth_service(db),
        google_client=google_client,
    )


async def get_post_generation_service(
    db: AsyncSession = Depends(get_db),
) -> GmbPostGenerationService:
    return GmbPostGenerationService(
        db=db,
        settings=settings,
        location_repo=GmbLocationRepository(db),
        context_repo=BusinessContextRepository(db),
        attempt_repo=GmbPostGenerationAttemptRepository(db),
        generator=await get_post_generator(settings),
        image_service=_get_post_image_service(db),
    )


def get_post_publishing_service(db: AsyncSession = Depends(get_db)) -> GmbPostPublishingService:
    # GMB-6: same OAuth/Google-client wiring `get_location_service`/
    # `get_reply_generation_service` already use, no second instance.
    return GmbPostPublishingService(
        db=db,
        settings=settings,
        redis_client=redis_client,
        location_repo=GmbLocationRepository(db),
        context_repo=BusinessContextRepository(db),
        account_repo=GmbAccountRepository(db),
        attempt_repo=GmbPostGenerationAttemptRepository(db),
        oauth_service=get_oauth_service(db),
        google_client=google_client,
        # GMB-10E: same singleton store the image service uses.
        image_store=_get_post_image_store(),
        # GMB-10F: edit / publish-now interact with an active schedule.
        schedule_repo=GmbPostScheduleRepository(db),
    )


def get_post_verification_service(db: AsyncSession = Depends(get_db)) -> GmbPostPublicationVerificationService:
    """GMB-12I-1: owner-triggered PUBLISH_UNKNOWN verification; shares the
    publishing service's per-post lock and Google helpers."""
    return GmbPostPublicationVerificationService(
        db=db, settings=settings, publishing=get_post_publishing_service(db), google_client=google_client
    )


def get_post_schedule_service(db: AsyncSession = Depends(get_db)) -> GmbPostScheduleService:
    """GMB-10F: owner-facing schedule create/reschedule/cancel + reads. No
    publishing service here — only the worker executes schedules."""
    return GmbPostScheduleService(
        db=db,
        settings=settings,
        redis_client=redis_client,
        schedule_repo=GmbPostScheduleRepository(db),
        attempt_repo=GmbPostGenerationAttemptRepository(db),
        location_repo=GmbLocationRepository(db),
        account_repo=GmbAccountRepository(db),
        context_repo=BusinessContextRepository(db),
        image_store=_get_post_image_store(),
    )


def get_post_series_service(db: AsyncSession = Depends(get_db)) -> GmbPostSeriesService:
    """GMB-10G: owner-facing series operations, the approval hook and reads. It
    schedules through the existing 10F service; drafts are generated only by the
    series worker, so no generation service is wired here."""
    return GmbPostSeriesService(
        db=db,
        settings=settings,
        series_repo=GmbPostSeriesRepository(db),
        attempt_repo=GmbPostGenerationAttemptRepository(db),
        location_repo=GmbLocationRepository(db),
        account_repo=GmbAccountRepository(db),
        context_repo=BusinessContextRepository(db),
        schedule_repo=GmbPostScheduleRepository(db),
        schedule_service=get_post_schedule_service(db),
    )


def get_audit_service(db: AsyncSession = Depends(get_db)) -> GmbAuditService:
    """GMB-AUDIT-1: API side only — queues and reads audits, never calls Google."""
    return GmbAuditService(
        db=db,
        settings=settings,
        audit_repo=GmbAuditRepository(db),
        location_repo=GmbLocationRepository(db),
        account_repo=GmbAccountRepository(db),
    )


def get_audit_action_service(db: AsyncSession = Depends(get_db)) -> GmbAuditActionService:
    """GMB-AUDIT-5 Action Center (owner reads + status changes; actions are created only by the audit worker)."""
    return GmbAuditActionService(action_repo=GmbAuditActionRepository(db))


def get_fix_service(db: AsyncSession = Depends(get_db)):
    """GMB-AUTOFIX-P2 business-description fixes (API side: proposals and decisions; only the fix worker writes to
    Google). Module globals are read at call time so tests can swap `settings`, `redis_client` and `google_client`."""
    from app.repositories.gmb_audit_fix_repository import GmbAuditFixRepository
    from app.services.fix.service import GmbAuditFixService

    account_repo = GmbAccountRepository(db)
    return GmbAuditFixService(
        db=db,
        settings=settings,
        fix_repo=GmbAuditFixRepository(db),
        action_repo=GmbAuditActionRepository(db),
        location_repo=GmbLocationRepository(db),
        account_repo=account_repo,
        context_repo=BusinessContextRepository(db),
        owner_service_repo=GmbOwnerServiceRepository(db),
        oauth_service=GmbOAuthService(settings=settings, oauth_state_repo=OAuthStateRepository(db),
                                      gmb_account_repo=account_repo, google_client=google_client),
        google_client=google_client,
        redis_client=redis_client,
    )


def get_services_fix_service(db: AsyncSession = Depends(get_db)):
    """GMB-AUTOFIX P3.5 services fixes (API side: options, proposals, approval). Composes the P2 fix service so
    ownership, eligibility, restriction and quota rules are the same code. Nothing here writes to Google."""
    from app.services.fix.service_proposals import GmbServicesFixService

    return GmbServicesFixService(p2_service=get_fix_service(db=db))


def get_audit_schedule_service(db: AsyncSession = Depends(get_db)) -> GmbAuditScheduleService:
    """GMB-AUDIT-5 recurring audit schedules (definition only; the audit worker runs them)."""
    return GmbAuditScheduleService(
        settings=settings,
        schedule_repo=GmbAuditScheduleRepository(db),
        audit_repo=GmbAuditRepository(db),
        location_repo=GmbLocationRepository(db),
        account_repo=GmbAccountRepository(db),
    )


_get_current_user_id_str = build_current_user_id_dependency(
    secret_key=settings.jwt_secret_key,
    algorithm=settings.jwt_algorithm,
    issuer=settings.jwt_issuer,
    audience=settings.jwt_audience,
)


async def get_current_user_id(user_id: str = Depends(_get_current_user_id_str)) -> uuid.UUID:
    return uuid.UUID(user_id)


async def get_unrestricted_user_id(user_id: uuid.UUID = Depends(get_current_user_id)) -> uuid.UUID:
    """H1 / H-1 (2026-11-24): the caller, refused when their account is
    restricted — an open deletion request, a manual hard delete in progress
    (locked), or deleted within the tombstone window (auth-service keeps a
    deleted id in the restricted set, so a still-valid pre-lock access token
    can't act for an identity that no longer exists). 403 `ACCOUNT_RESTRICTED`;
    503 while restriction state is unknown (fail closed). Used on the routes
    that START Google access or automation (location discovery, enabling a
    location, automation settings / consent grants); disabling and revoking
    stay open. With enforcement OFF the gate answers ALLOW — admin-service's
    hard delete refuses to run in that state (H-2)."""
    await require_unrestricted(user_id)
    return user_id

# ---------------------------------------------------------------------------
# Sendlo V1.1.3 account deletion — admin-service saga step. The first
# inbound admin-service call into gmb-service: gated by the shared
# ADMIN_SERVICE_CREDENTIAL (fails closed on mismatch), never a creator JWT.
# ---------------------------------------------------------------------------
get_admin_service_caller = build_admin_service_auth_dependency(expected_credential=settings.admin_service_credential)


def get_fix_resolution_service(db: AsyncSession = Depends(get_db)):
    """GMB-AUTOFIX M2.5: two-person manual resolution of W5 fixes (admin-service only; no Google client at all)."""
    from app.services.fix.resolution import GmbFixResolutionService

    return GmbFixResolutionService(db)


def get_admin_purge_service(db: AsyncSession = Depends(get_db)) -> AdminPurgeService:
    return AdminPurgeService(
        session=db,
        google_client=google_client,
        post_image_store=_get_post_image_store(),
        photo_store=_get_location_photo_store(),
    )


# ---------------------------------------------------------------------------
# Unified Notifications Phase 1.1: gmb event outbox health. Read-only; one monitor per process so
# the public `/health` answer can be cached.
# ---------------------------------------------------------------------------
# A plain internal read (no acting administrator), same credential as the restriction status probe.
get_internal_service_caller = build_service_auth_dependency(expected_credential=settings.admin_service_credential)

_outbox_health_monitor = None


def get_outbox_health_monitor():
    from app.db.session import database
    from app.services.gmb_event_outbox_monitor import OutboxHealthMonitor

    global _outbox_health_monitor
    if _outbox_health_monitor is None:
        _outbox_health_monitor = OutboxHealthMonitor(
            settings=settings, session_scope=database.session_scope, redis=redis_client
        )
    return _outbox_health_monitor

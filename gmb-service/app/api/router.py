"""Aggregates all gmb-service API routers under a single `api_router`.

Every route is nested under `/gmb/*` (see each router's own paths) so
Nginx can route the whole service by one prefix (`/api/v1/gmb`) without
colliding with instagram-service's existing `/api/v1/oauth/*` and
`/api/v1/accounts` routes — see infra/nginx/conf.d/sendlo.conf.
"""

from fastapi import APIRouter

from app.api.v1.analytics import router as analytics_router
from app.api.v1.audits import router as audits_router
from app.api.v1.audit_center import router as audit_center_router
from app.api.v1.audit_fixes import router as audit_fixes_router
from app.api.v1.service_fixes import router as service_fixes_router
from app.api.v1.automation_settings import router as automation_settings_router
from app.api.v1.business_context import router as business_context_router
from app.api.v1.internal_locations import router as internal_locations_router
from app.api.v1.internal_users import router as internal_users_router
from app.api.v1.internal_fix_resolutions import router as internal_fix_resolutions_router
from app.api.v1.internal_event_outbox import router as internal_event_outbox_router
from app.api.v1.location_photos import router as location_photos_router
from app.api.v1.locations import router as locations_router
from app.api.v1.oauth import router as oauth_router
from app.api.v1.owner_services import router as owner_services_router
from app.api.v1.post_automation import router as post_automation_router
from app.api.v1.post_series import router as post_series_router
from app.api.v1.posts import router as posts_router
from app.api.v1.reply import router as reply_router
from app.api.v1.reviews import router as reviews_router
import app.core.account_restriction as account_restriction
from app.core.config import get_settings
from app.models.account_restriction_snapshot import account_restriction_worker_status
from sendlo_shared.account_restriction_status import build_restriction_status_router
from sendlo_shared.security import build_service_auth_dependency

api_router = APIRouter()
api_router.include_router(oauth_router, tags=["gmb-oauth"])
api_router.include_router(locations_router, tags=["gmb-locations"])
api_router.include_router(business_context_router, tags=["gmb-business-context"])
api_router.include_router(owner_services_router, tags=["gmb-owner-services"])
api_router.include_router(automation_settings_router, tags=["gmb-automation-settings"])
api_router.include_router(post_automation_router, tags=["gmb-post-automation"])
api_router.include_router(reviews_router, tags=["gmb-reviews"])
# AI-COMMON-3: review-reply generation.
api_router.include_router(reply_router, tags=["gmb-reply-ai"])
# AI-COMMON-4: post-content generation.
api_router.include_router(posts_router, tags=["gmb-post-ai"])
# GMB-10G: recurring post series.
api_router.include_router(post_series_router, tags=["gmb-post-series"])
# GMB-AUDIT-1: Google Business Profile deep audit.
api_router.include_router(audits_router, tags=["gmb-audits"])
api_router.include_router(audit_center_router, tags=["gmb-audit-center"])
api_router.include_router(audit_fixes_router, tags=["gmb-audit-fixes"])
api_router.include_router(service_fixes_router, tags=["gmb-service-fixes"])
# GMB-PHOTOS-1: owner business photos -> Google location media.
api_router.include_router(location_photos_router, tags=["gmb-location-photos"])
# Task 16: business analytics.
api_router.include_router(analytics_router, tags=["gmb-analytics"])
api_router.include_router(internal_locations_router, tags=["internal"])
api_router.include_router(internal_users_router, tags=["internal-admin"])
# GMB-AUTOFIX M2.5: two-person manual resolution of W5 fixes (admin-service credential only).
api_router.include_router(internal_fix_resolutions_router, tags=["internal-admin"])
# Unified Notifications Phase 1.1: read-only event outbox / publisher health (internal credential only).
api_router.include_router(internal_event_outbox_router, tags=["internal-admin"])

# H1 / H-2 (2026-11-24): read-only probe admin-service's manual hard delete uses to refuse to run unless this
# service's account-restriction gate is enabled and ready (fail closed). Admin-service credential only.
api_router.include_router(
    build_restriction_status_router(
        gate_provider=lambda: account_restriction.restriction_gate,
        # Plain internal caller: admin-service and auth-service (audit AD-05) both ask.
        caller_dependency=build_service_auth_dependency(expected_credential=get_settings().admin_service_credential),
        service="gmb-service",
        worker_table=account_restriction_worker_status,
        session_factory=account_restriction.worker_status_sessions,
    ),
    prefix="/internal",
    tags=["internal-admin"],
)

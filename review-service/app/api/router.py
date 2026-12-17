"""Aggregates all review-service API routers under a single `api_router`,
mounted at `/api/v1` by `create_app()`.

Three surfaces, deliberately separate:

  - console  — `/api/v1/review/*`   — creator JWT, on Nginx's catch-all vhost
  - public   — `/api/v1/r/*`        — no auth, IP rate-limited, on the
                                      `sendlo.one` vhost
  - internal — `/api/v1/internal/*` — ADMIN_SERVICE_CREDENTIAL, NO Nginx
                                      location (internal network only)
"""

from fastapi import APIRouter

from app.api.v1.console.analytics import router as console_analytics_router
from app.api.v1.console.business_context import router as console_business_context_router
from app.api.v1.console.business_services import router as console_business_services_router
from app.api.v1.console.businesses import router as console_businesses_router
from app.api.v1.console.campaigns import router as console_campaigns_router
from app.api.v1.console.catalog import router as console_catalog_router
from app.api.v1.console.locations import router as console_locations_router
from app.api.v1.console.questionnaire_drafts import router as console_questionnaire_drafts_router
from app.api.v1.console.review_inbox import router as console_review_inbox_router
from app.api.v1.internal.ai_image_providers import router as internal_ai_image_providers_router
from app.api.v1.internal.ai_providers import router as internal_ai_providers_router
from app.api.v1.internal.business_context import router as internal_business_context_router
from app.api.v1.internal.catalog import router as internal_catalog_router
from app.api.v1.internal.niche_questionnaire_drafts import (
    router as internal_niche_questionnaire_drafts_router,
)
from app.api.v1.internal.questionnaire_drafts import router as internal_questionnaire_drafts_router
from app.api.v1.internal.users import router as internal_users_router
from app.api.v1.public.collector import router as public_collector_router
from app.api.v1.public.completion import router as public_completion_router
from app.api.v1.public.questionnaire import router as public_questionnaire_router
from app.api.v1.public.review_generation import router as public_review_generation_router
from app.api.v1.public.review_handoff import router as public_review_handoff_router
import app.core.account_restriction as account_restriction
from app.core.config import get_settings
from app.models.account_restriction_snapshot import account_restriction_worker_status
from sendlo_shared.account_restriction_status import build_restriction_status_router
from sendlo_shared.security import build_service_auth_dependency

api_router = APIRouter()

# --- Console (creator JWT) ---
api_router.include_router(console_businesses_router, tags=["review-businesses"])
api_router.include_router(console_locations_router, tags=["review-locations"])
api_router.include_router(console_campaigns_router, tags=["review-campaigns"])
api_router.include_router(console_catalog_router, tags=["review-catalog"])
api_router.include_router(console_business_context_router, tags=["review-business-context"])
api_router.include_router(console_business_services_router, tags=["review-business-services"])
api_router.include_router(console_questionnaire_drafts_router, tags=["review-questionnaire-drafts"])
api_router.include_router(console_analytics_router, tags=["review-analytics"])
api_router.include_router(console_review_inbox_router, tags=["review-inbox"])

# --- Public collector (no auth, IP rate-limited) ---
api_router.include_router(public_collector_router, tags=["review-public"])
api_router.include_router(public_questionnaire_router, tags=["review-public-questionnaire"])
api_router.include_router(public_completion_router, tags=["review-public-completion"])
api_router.include_router(public_review_generation_router, tags=["review-public-generation"])
api_router.include_router(public_review_handoff_router, tags=["review-public-handoff"])

# --- Internal (admin-service credential, no public Nginx location) ---
api_router.include_router(internal_business_context_router, tags=["internal-admin"])
api_router.include_router(internal_catalog_router, tags=["internal-admin"])
api_router.include_router(internal_questionnaire_drafts_router, tags=["internal-admin"])
api_router.include_router(internal_niche_questionnaire_drafts_router, tags=["internal-admin"])
api_router.include_router(internal_ai_providers_router, tags=["internal-admin"])
api_router.include_router(internal_ai_image_providers_router, tags=["internal-admin"])
api_router.include_router(internal_users_router, tags=["internal-admin"])

# H1 / H-2 (2026-11-24): read-only probe admin-service's manual hard delete uses to refuse to run unless this
# service's account-restriction gate is enabled and ready (fail closed). Admin-service credential only.
api_router.include_router(
    build_restriction_status_router(
        gate_provider=lambda: account_restriction.restriction_gate,
        # Plain internal caller: admin-service and auth-service (audit AD-05) both ask.
        caller_dependency=build_service_auth_dependency(expected_credential=get_settings().admin_service_credential),
        service="review-service",
        worker_table=account_restriction_worker_status,
        session_factory=account_restriction.worker_status_sessions,
    ),
    prefix="/internal",
    tags=["internal-admin"],
)

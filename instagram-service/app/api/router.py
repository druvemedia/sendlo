"""Aggregates all instagram-service API routers under a single `api_router`."""

from fastapi import APIRouter

from app.api.v1.internal_instagram_account import router as internal_instagram_account_router
from app.api.v1.media import router as media_router
from app.api.v1.oauth import router as oauth_router
from app.api.v1.status import router as status_router
import app.core.account_restriction as account_restriction
from app.core.config import get_settings
from app.models.account_restriction_snapshot import account_restriction_worker_status
from sendlo_shared.account_restriction_status import build_restriction_status_router
from sendlo_shared.security import build_service_auth_dependency

api_router = APIRouter()
api_router.include_router(oauth_router, tags=["oauth"])
api_router.include_router(status_router, tags=["instagram"])
api_router.include_router(media_router, tags=["media"])
# Admin-scoped, read-only, gated by the shared ADMIN_SERVICE_CREDENTIAL
# instead of a creator JWT (Super Admin Control Plane project). Not
# registered in `infra/nginx/conf.d/sendlo.conf`'s public ingress —
# internal-network-only, same as every other service's `/internal/*`.
api_router.include_router(internal_instagram_account_router, prefix="/internal", tags=["internal-admin"])

# Milestone 8 will mount the /send-dm router here, e.g.:
# from app.api.v1.dm import router as dm_router
# api_router.include_router(dm_router, tags=["dm"])

# H1 / H-2 (2026-11-24): read-only probe admin-service's manual hard delete uses to refuse to run unless this
# service's account-restriction gate is enabled and ready (fail closed). Admin-service credential only.
api_router.include_router(
    build_restriction_status_router(
        gate_provider=lambda: account_restriction.restriction_gate,
        # Plain internal caller: admin-service and auth-service (audit AD-05) both ask.
        caller_dependency=build_service_auth_dependency(expected_credential=get_settings().admin_service_credential),
        service="instagram-service",
        worker_table=account_restriction_worker_status,
        session_factory=account_restriction.worker_status_sessions,
    ),
    prefix="/internal",
    tags=["internal-admin"],
)

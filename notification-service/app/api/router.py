"""Aggregates notification-service's API routers. `/internal/*` is
admin-scoped (`ADMIN_SERVICE_CREDENTIAL`), consumed only by admin-service —
nginx grants it no public location block, same as every other service's
own `/internal/*`. `/notifications/*` (Gate 3) is creator-facing, JWT-gated,
and IS publicly reachable (nginx location provisioned in Gate 1 ahead of
this route existing).
"""

from fastapi import APIRouter

from app.api.v1.internal_campaigns import router as internal_campaigns_router
from app.api.v1.internal_dashboard import router as internal_dashboard_router
from app.api.v1.internal_deliveries import router as internal_deliveries_router
from app.api.v1.internal_rules import router as internal_rules_router
from app.api.v1.internal_templates import router as internal_templates_router
from app.api.v1.internal_users import router as internal_users_router
from app.api.v1.notifications import router as notifications_router
from app.api.v1.notifications_realtime import router as notifications_realtime_router
import app.core.account_restriction as account_restriction
from app.core.config import get_settings
from app.models.account_restriction_snapshot import account_restriction_worker_status
from sendlo_shared.account_restriction_status import build_restriction_status_router
from sendlo_shared.security import build_service_auth_dependency

api_router = APIRouter()
api_router.include_router(internal_templates_router, prefix="/internal", tags=["internal-admin"])
api_router.include_router(internal_rules_router, prefix="/internal", tags=["internal-admin"])
api_router.include_router(internal_deliveries_router, prefix="/internal", tags=["internal-admin"])
api_router.include_router(internal_campaigns_router, prefix="/internal", tags=["internal-admin"])
api_router.include_router(internal_dashboard_router, prefix="/internal", tags=["internal-admin"])
api_router.include_router(internal_users_router, prefix="/internal", tags=["internal-admin"])
# R2: before `notifications_router`, so `/realtime/*` is never read as a notification id.
api_router.include_router(notifications_realtime_router, prefix="/notifications", tags=["notifications"])
api_router.include_router(notifications_router, prefix="/notifications", tags=["notifications"])

# H1 / H-2 (2026-11-24): read-only probe admin-service's manual hard delete uses to refuse to run unless this
# service's account-restriction gate is enabled and ready (fail closed). Admin-service credential only.
api_router.include_router(
    build_restriction_status_router(
        gate_provider=lambda: account_restriction.restriction_gate,
        # Plain internal caller: admin-service and auth-service (audit AD-05) both ask.
        caller_dependency=build_service_auth_dependency(expected_credential=get_settings().admin_service_credential),
        service="notification-service",
        worker_table=account_restriction_worker_status,
        session_factory=account_restriction.worker_status_sessions,
    ),
    prefix="/internal",
    tags=["internal-admin"],
)

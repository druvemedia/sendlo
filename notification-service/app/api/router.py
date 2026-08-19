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

api_router = APIRouter()
api_router.include_router(internal_templates_router, prefix="/internal", tags=["internal-admin"])
api_router.include_router(internal_rules_router, prefix="/internal", tags=["internal-admin"])
api_router.include_router(internal_deliveries_router, prefix="/internal", tags=["internal-admin"])
api_router.include_router(internal_campaigns_router, prefix="/internal", tags=["internal-admin"])
api_router.include_router(internal_dashboard_router, prefix="/internal", tags=["internal-admin"])
api_router.include_router(internal_users_router, prefix="/internal", tags=["internal-admin"])
api_router.include_router(notifications_router, prefix="/notifications", tags=["notifications"])

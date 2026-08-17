"""Aggregates notification-service's API routers. `/internal/*` is
admin-scoped (`ADMIN_SERVICE_CREDENTIAL`), consumed only by admin-service —
nginx grants it no public location block, same as every other service's
own `/internal/*`. Creator-facing `/notifications/*` is added starting
Gate 3 (plan §6b/§15).
"""

from fastapi import APIRouter

from app.api.v1.internal_deliveries import router as internal_deliveries_router
from app.api.v1.internal_rules import router as internal_rules_router
from app.api.v1.internal_templates import router as internal_templates_router

api_router = APIRouter()
api_router.include_router(internal_templates_router, prefix="/internal", tags=["internal-admin"])
api_router.include_router(internal_rules_router, prefix="/internal", tags=["internal-admin"])
api_router.include_router(internal_deliveries_router, prefix="/internal", tags=["internal-admin"])

"""Aggregates usage-service's API routers. `/usage/*` is creator-facing
(JWT); `/internal/*` is admin-scoped (`ADMIN_SERVICE_CREDENTIAL`), consumed
only by admin-service — nginx grants it no public location block, same as
payment-service's own `/internal/*`.
"""

from fastapi import APIRouter

from app.api.v1.internal_usage import router as internal_usage_router
from app.api.v1.usage import router as usage_router

api_router = APIRouter()
api_router.include_router(usage_router, prefix="/usage", tags=["usage"])
api_router.include_router(internal_usage_router, prefix="/internal", tags=["internal-admin"])

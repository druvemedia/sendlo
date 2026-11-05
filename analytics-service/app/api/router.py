"""Aggregates all analytics-service API routers under a single `api_router`."""

from fastapi import APIRouter

from app.api.v1.analytics import router as analytics_router
from app.api.v1.events import router as events_router
from app.api.v1.internal_users import router as internal_users_router
from app.api.v1.platform_analytics import router as platform_analytics_router

api_router = APIRouter()
api_router.include_router(analytics_router, tags=["analytics"])
api_router.include_router(events_router, tags=["events"])
api_router.include_router(platform_analytics_router, tags=["platform-analytics"])
api_router.include_router(internal_users_router, prefix="/internal", tags=["internal-admin"])

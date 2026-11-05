"""Aggregates all webhook-service API routers under a single `api_router`."""

from fastapi import APIRouter

from app.api.v1.internal_events import router as internal_events_router
from app.api.v1.webhook import router as webhook_router

api_router = APIRouter()
api_router.include_router(webhook_router, tags=["webhook"])
api_router.include_router(internal_events_router, prefix="/internal", tags=["internal-admin"])

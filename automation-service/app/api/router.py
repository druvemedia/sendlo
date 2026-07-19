"""Aggregates all automation-service API routers under a single `api_router`."""

from fastapi import APIRouter, Depends

from app.api.deps import require_capability
from app.api.v1.automation import router as automation_router

api_router = APIRouter()
# Milestone 10: gated once, here, rather than duplicated across each of the
# five Automation CRUD endpoints.
api_router.include_router(
    automation_router,
    prefix="/automation",
    tags=["automation"],
    dependencies=[Depends(require_capability)],
)

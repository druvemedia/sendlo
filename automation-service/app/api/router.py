"""Aggregates all automation-service API routers under a single `api_router`."""

from fastapi import APIRouter, Depends

from app.api.deps import require_capability
from app.api.v1.automation import router as automation_router
from app.api.v1.builder import router as builder_router
from app.api.v1.message_template import router as message_template_router
from app.api.v1.workflow import router as workflow_router

api_router = APIRouter()
# Milestone 10: gated once, here, rather than duplicated across each of the
# five Automation CRUD endpoints.
api_router.include_router(
    automation_router,
    prefix="/automation",
    tags=["automation"],
    dependencies=[Depends(require_capability)],
)
# Same prefix/gate as automation_router (a workflow is meaningless without
# a connected Instagram account, same as an automation) — separate file
# since publishing is a distinct concern from Automation CRUD.
api_router.include_router(
    workflow_router,
    prefix="/automation",
    tags=["workflow"],
    dependencies=[Depends(require_capability)],
)
# Frontend-support endpoints (builder metadata, workflow analyze/lint
# preview, dry-run test) — same prefix/gate as automation/workflow, since
# none of these are meaningful without a connected Instagram account either.
api_router.include_router(
    builder_router,
    prefix="/automation",
    tags=["builder"],
    dependencies=[Depends(require_capability)],
)
# Foundation Sprint, Feature 3: NOT capability-gated — a creator should be
# able to draft message templates before finishing their Instagram
# connection (unlike automations, which are meaningless without one).
api_router.include_router(
    message_template_router, prefix="/message-templates", tags=["message-templates"]
)

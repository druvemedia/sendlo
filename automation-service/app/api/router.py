"""Aggregates all automation-service API routers under a single `api_router`."""

from fastapi import APIRouter, Depends

from app.api.deps import require_capability
from app.api.v1.automation import router as automation_router
from app.api.v1.builder import router as builder_router
from app.api.v1.internal_automation import router as internal_automation_router
from app.api.v1.message_template import router as message_template_router
from app.api.v1.workflow import router as workflow_router
import app.core.account_restriction as account_restriction
from app.core.config import get_settings
from app.models.account_restriction_snapshot import account_restriction_worker_status
from sendlo_shared.account_restriction_status import build_restriction_status_router
from sendlo_shared.security import build_service_auth_dependency

api_router = APIRouter()
# Admin-scoped, read-only, gated by the shared ADMIN_SERVICE_CREDENTIAL
# instead of a creator JWT (Super Admin Control Plane project). Not
# registered in `infra/nginx/conf.d/sendlo.conf`'s public ingress —
# internal-network-only, same as every other service's `/internal/*`.
api_router.include_router(internal_automation_router, prefix="/internal", tags=["internal-admin"])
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

# H1 / H-2 (2026-11-24): read-only probe admin-service's manual hard delete uses to refuse to run unless this
# service's account-restriction gate is enabled and ready (fail closed). Admin-service credential only.
api_router.include_router(
    build_restriction_status_router(
        gate_provider=lambda: account_restriction.restriction_gate,
        # Plain internal caller: admin-service and auth-service (audit AD-05) both ask.
        caller_dependency=build_service_auth_dependency(expected_credential=get_settings().admin_service_credential),
        service="automation-service",
        worker_table=account_restriction_worker_status,
        session_factory=account_restriction.worker_status_sessions,
    ),
    prefix="/internal",
    tags=["internal-admin"],
)

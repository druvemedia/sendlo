"""Aggregates all whatsapp-service API routers under a single `api_router`.

Every route is nested under `/whatsapp/*` (see each router's own paths) so
Nginx can route the whole service by one prefix (`/api/v1/whatsapp`) without
colliding with any other service's routes — see infra/nginx/conf.d/sendlo.conf.

Webhook ingestion stays in webhook-service (never mounted here) — see
`docs/architecture/06-channel-architecture.md`'s placement note.
"""

from fastapi import APIRouter

from app.api.v1.accounts import router as accounts_router
from app.api.v1.conversations import router as conversations_router
from app.api.v1.internal_whatsapp_account import router as internal_whatsapp_account_router
from app.api.v1.internal_whatsapp_inbound_dlq import router as internal_whatsapp_inbound_dlq_router
from app.api.v1.internal_whatsapp_outbound_send import router as internal_whatsapp_outbound_send_router
from app.api.v1.internal_whatsapp_send_limits import router as internal_whatsapp_send_limits_router
from app.api.v1.realtime import router as realtime_router
import app.core.account_restriction as account_restriction
from app.core.config import get_settings
from app.models.account_restriction_snapshot import account_restriction_worker_status
from sendlo_shared.account_restriction_status import build_restriction_status_router
from sendlo_shared.security import build_service_auth_dependency

api_router = APIRouter()
api_router.include_router(accounts_router, tags=["whatsapp-accounts"])
api_router.include_router(conversations_router, tags=["whatsapp-conversations"])
# Client-facing WebSocket notification channel (Phase 1D) — ticket-
# authenticated, never a source of truth; see app/api/v1/realtime.py.
api_router.include_router(realtime_router, tags=["whatsapp-realtime"])
# Admin-scoped, gated by the shared ADMIN_SERVICE_CREDENTIAL instead of a
# creator JWT (Super Admin Control Plane project, Phase 1C). Not registered
# in infra/nginx/conf.d/sendlo.conf's public ingress — internal-network-only,
# same as every other service's `/internal/*`.
api_router.include_router(internal_whatsapp_account_router, prefix="/internal", tags=["internal-admin"])
# H3-6-D — read-only UNKNOWN-outbound-send investigation tooling, same
# admin-only trust boundary as the purge route above; no mutation route of
# any kind lives here or is planned for it (see the router's own docstring).
api_router.include_router(internal_whatsapp_outbound_send_router, prefix="/internal", tags=["internal-admin"])
api_router.include_router(internal_whatsapp_inbound_dlq_router, prefix="/internal", tags=["internal-admin"])
api_router.include_router(internal_whatsapp_send_limits_router, prefix="/internal", tags=["internal-admin"])

# H1 / H-2 (2026-11-24): read-only probe admin-service's manual hard delete uses to refuse to run unless this
# service's account-restriction gate is enabled and ready (fail closed). Admin-service credential only.
api_router.include_router(
    build_restriction_status_router(
        gate_provider=lambda: account_restriction.restriction_gate,
        # Plain internal caller: admin-service and auth-service (audit AD-05) both ask.
        caller_dependency=build_service_auth_dependency(expected_credential=get_settings().admin_service_credential),
        service="whatsapp-service",
        worker_table=account_restriction_worker_status,
        session_factory=account_restriction.worker_status_sessions,
    ),
    prefix="/internal",
    tags=["internal-admin"],
)

"""Aggregates all payment-service API routers under a single `api_router`.
Every route is JWT-protected except `webhook` (Razorpay calls that one) and
`billing`'s `/health` (an unauthenticated operational endpoint — see its
own docstring). The three `internal_*` routers are mounted under
`/internal`, gated by the admin-service credential instead of a creator
JWT — see their own module docstrings. Nginx grants `/internal` no public
location block (internal-network-only, same as analytics-service's
`/platform-analytics/*`)."""

from fastapi import APIRouter

import app.core.account_restriction as account_restriction
from app.core.config import get_settings
from app.models.account_restriction_snapshot import account_restriction_worker_status
from sendlo_shared.account_restriction_status import build_restriction_status_router
from sendlo_shared.security import build_service_auth_dependency

from app.api.v1.billing import router as billing_router
from app.api.v1.checkout import router as checkout_router
from app.api.v1.internal_feature import router as internal_feature_router
from app.api.v1.internal_payment import router as internal_payment_router
from app.api.v1.internal_plan import router as internal_plan_router
from app.api.v1.internal_subscription import router as internal_subscription_router
from app.api.v1.internal_subscription_overrides import router as internal_subscription_overrides_router
from app.api.v1.invoice import router as invoice_router
from app.api.v1.payment import router as payment_router
from app.api.v1.plan import router as plan_router
from app.api.v1.subscription import router as subscription_router
from app.api.v1.webhook import router as webhook_router

api_router = APIRouter()
api_router.include_router(plan_router, prefix="/plans", tags=["plans"])
api_router.include_router(checkout_router, prefix="/checkout", tags=["checkout"])
api_router.include_router(subscription_router, prefix="/subscription", tags=["subscription"])
api_router.include_router(payment_router, prefix="/payments", tags=["payments"])
api_router.include_router(invoice_router, prefix="/invoices", tags=["invoices"])
api_router.include_router(webhook_router, prefix="/webhook", tags=["webhook"])
api_router.include_router(billing_router, prefix="/billing", tags=["billing"])
api_router.include_router(internal_plan_router, prefix="/internal", tags=["internal-admin"])
api_router.include_router(internal_feature_router, prefix="/internal", tags=["internal-admin"])
api_router.include_router(internal_subscription_router, prefix="/internal", tags=["internal-admin"])
api_router.include_router(internal_subscription_overrides_router, prefix="/internal", tags=["internal-admin"])
api_router.include_router(internal_payment_router, prefix="/internal", tags=["internal-admin"])
# H1 (2026-11-25): read-only probe admin-service's hard delete and deletion worker check before running.
api_router.include_router(
    build_restriction_status_router(
        gate_provider=lambda: account_restriction.restriction_gate,
        # Plain internal caller: admin-service and auth-service (audit AD-05) both ask.
        caller_dependency=build_service_auth_dependency(expected_credential=get_settings().admin_service_credential),
        service="payment-service",
        worker_table=account_restriction_worker_status,
        session_factory=account_restriction.worker_status_sessions,
    ),
    prefix="/internal",
    tags=["internal-admin"],
)

"""Aggregates all admin-service API routers under a single `api_router`,
itself mounted under `/admin` — giving `/api/v1/admin/*`, the one prefix
nginx grants a real public (gated) ingress for, unlike every internal-only
`/api/v1/internal/*` route the owning services expose (see
`infra/nginx/conf.d/sendlo.conf`).
"""

from fastapi import APIRouter

from app.api.v1.admins import router as admins_router
from app.api.v1.audit_logs import router as audit_logs_router
from app.api.v1.auth import router as auth_router
from app.api.v1.automations import router as automations_router
from app.api.v1.dashboard import router as dashboard_router
from app.api.v1.deletion_requests import router as deletion_requests_router
from app.api.v1.features import router as features_router
from app.api.v1.instagram_accounts import router as instagram_accounts_router
from app.api.v1.notifications import router as notifications_router
from app.api.v1.operations import router as operations_router
from app.api.v1.payments import router as payments_router
from app.api.v1.plans import router as plans_router
from app.api.v1.retired_password_auth import router as retired_password_auth_router
from app.api.v1.review import router as review_router
from app.api.v1.roles import router as roles_router
from app.api.v1.gmb_fix_resolutions import router as gmb_fix_resolutions_router
from app.api.v1.subscriptions import router as subscriptions_router
from app.api.v1.usage import router as usage_router
from app.api.v1.users import router as users_router

_admin_router = APIRouter(prefix="/admin")
_admin_router.include_router(auth_router, tags=["admin-auth"])
_admin_router.include_router(retired_password_auth_router, tags=["admin-auth"])
_admin_router.include_router(dashboard_router, tags=["admin-dashboard"])
_admin_router.include_router(users_router, tags=["admin-users"])
_admin_router.include_router(plans_router, tags=["admin-plans"])
_admin_router.include_router(features_router, tags=["admin-features"])
_admin_router.include_router(subscriptions_router, tags=["admin-subscriptions"])
_admin_router.include_router(usage_router, tags=["admin-usage"])
_admin_router.include_router(payments_router, tags=["admin-payments"])
# Super Admin Control Plane project — previously MISSING.
_admin_router.include_router(automations_router, tags=["admin-automations"])
_admin_router.include_router(instagram_accounts_router, tags=["admin-instagram"])
# Notification Platform project.
_admin_router.include_router(notifications_router, tags=["admin-notifications"])
# GAP-1 — Review Collector Super Admin surface.
_admin_router.include_router(review_router, tags=["admin-review"])
_admin_router.include_router(operations_router, tags=["admin-operations"])
# Sendlo V1.1 — user account deletion requests (Super Admin review).
_admin_router.include_router(deletion_requests_router, tags=["admin-deletion-requests"])
_admin_router.include_router(admins_router, tags=["admin-admins"])
_admin_router.include_router(roles_router, tags=["admin-roles"])
# GMB-AUTOFIX M2.5: two-person manual resolution of GMB fixes whose write can no longer be checked.
_admin_router.include_router(gmb_fix_resolutions_router, tags=["admin-gmb-fix-resolutions"])
_admin_router.include_router(audit_logs_router, tags=["admin-audit-logs"])

api_router = APIRouter()
api_router.include_router(_admin_router)

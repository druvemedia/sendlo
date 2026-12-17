"""FastAPI dependency wiring for admin-service's routes.

`get_current_admin_token`/`get_current_admin_id`/`get_current_admin_session_id`
verify an *admin* JWT (this service's own `jwt_secret_key`/`jwt_audience`,
distinct from every creator-facing service's shared value — see
`app/core/config.py`'s docstring), built from `build_current_token_dependency`
(the full-payload variant, not `build_current_user_id_dependency`) so the
`sid` claim is available — needed by `/auth/logout` (Admin Panel Phase 1.1
hardening, Phase 3) to know which session to revoke. Mirrors auth-service's
own `get_current_user_id`/`get_current_session_id` split in
`auth-service/app/api/deps.py` exactly, for the same reason.

`require_permission(code)` is the RBAC gate: it resolves the current
admin's effective permissions (via `RbacService`, which special-cases
`SUPER_ADMIN`) and raises `ForbiddenException` if `code` isn't among them.
Every route that reads or mutates another service's data via
`app/clients/*` depends on this, not just on being logged in.
"""

import uuid

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.gmb_service_client import GmbServiceClient
from app.services.gmb_fix_resolution_admin_service import GmbFixResolutionAdminService
from app.clients.analytics_service_client import AnalyticsServiceClient
from app.clients.auth_service_client import AuthServiceClient
from app.clients.payment_service_client import PaymentServiceClient
from app.clients.automation_service_client import AutomationServiceClient
from app.clients.instagram_service_client import InstagramServiceClient
from app.clients.notification_service_client import NotificationServiceClient
from app.clients.review_service_client import ReviewServiceClient
from app.clients.usage_service_client import UsageServiceClient
from app.clients.whatsapp_service_client import WhatsAppServiceClient
from app.core.config import get_settings
from app.core.redis import redis_client
from app.db.session import get_db
from app.repositories.admin_session_repository import AdminSessionRepository
from app.repositories.admin_user_repository import AdminUserRepository
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.account_deletion_operation_repository import AccountDeletionOperationRepository
from app.repositories.deletion_operation_repository import DeletionOperationRepository
from app.repositories.rbac_repository import RbacRepository
from app.services.admin_auth_service import AdminAuthService
from app.services.admin_management_service import AdminManagementService
from app.services.admin_sign_in_service import AdminSignInService
from app.services.entitlement_override_admin_service import EntitlementOverrideAdminService
from app.services.feature_catalog_admin_service import FeatureCatalogAdminService
from app.services.audience_resolver_service import AudienceResolverService
from app.services.notification_admin_service import NotificationAdminService
from app.services.plan_admin_service import PlanAdminService
from app.services.rbac_service import RbacService
from app.services.review_admin_service import ReviewAdminService
from app.services.user_admin_service import UserAdminService
from app.services.deletion_request_admin_service import DeletionRequestAdminService
from app.services.deletion_plan import RestrictionGuard, build_admin_purge_clients
from app.services.user_deletion_service import UserDeletionService
from sendlo_shared.exceptions import ForbiddenException, UnauthorizedException
from sendlo_shared.redis import build_rate_limit_dependency
from sendlo_shared.redis.one_time_session import OneTimeSessionStore
from sendlo_shared.security import TokenPayload
from sendlo_shared.security.dependencies import build_current_token_dependency

settings = get_settings()

# Deliberately a *separate instance* from any creator-facing service's
# dependency — built with admin-service's own secret/audience, so a
# creator's access token will fail to decode here (wrong secret) and an
# admin token will fail to decode anywhere else (wrong secret + audience).
get_current_admin_token = build_current_token_dependency(
    secret_key=settings.jwt_secret_key,
    algorithm=settings.jwt_algorithm,
    issuer=settings.jwt_issuer,
    audience=settings.jwt_audience,
)


async def get_current_admin_id(token: TokenPayload = Depends(get_current_admin_token)) -> uuid.UUID:
    return uuid.UUID(token.sub)


async def get_current_admin_session_id(token: TokenPayload = Depends(get_current_admin_token)) -> uuid.UUID:
    if token.sid is None:
        # Only possible for an access token issued before session tracking
        # existed — such a token is short-lived and will simply expire; no
        # session to revoke, but logout must still fail closed rather than
        # crash on `uuid.UUID(None)`.
        raise UnauthorizedException("Token has no associated session")
    return uuid.UUID(token.sid)


otp_request_rate_limit = build_rate_limit_dependency(
    redis_client, limit=5, window_seconds=60, scope="admin-otp-request"
)
otp_verify_rate_limit = build_rate_limit_dependency(
    redis_client, limit=10, window_seconds=60, scope="admin-otp-verify"
)
bootstrap_rate_limit = build_rate_limit_dependency(redis_client, limit=5, window_seconds=60, scope="admin-bootstrap")
refresh_rate_limit = build_rate_limit_dependency(redis_client, limit=20, window_seconds=60, scope="admin-refresh")

enrollment_sessions = OneTimeSessionStore(
    redis_client, namespace="admin_enrollment", ttl_seconds=900,
    error_code="ENROLLMENT_SESSION_INVALID", error_message="Enrolment session expired. Start again",
)


def get_admin_user_repo(db: AsyncSession = Depends(get_db)) -> AdminUserRepository:
    return AdminUserRepository(db)


def get_rbac_repo(db: AsyncSession = Depends(get_db)) -> RbacRepository:
    return RbacRepository(db)


def get_audit_log_repo(db: AsyncSession = Depends(get_db)) -> AuditLogRepository:
    return AuditLogRepository(db)


def get_admin_session_repo(db: AsyncSession = Depends(get_db)) -> AdminSessionRepository:
    return AdminSessionRepository(db)


def get_admin_auth_service(db: AsyncSession = Depends(get_db)) -> AdminAuthService:
    return AdminAuthService(
        settings=settings,
        admin_user_repo=AdminUserRepository(db),
        rbac_repo=RbacRepository(db),
        audit_log_repo=AuditLogRepository(db),
        session_repo=AdminSessionRepository(db),
    )


def get_admin_management_service(db: AsyncSession = Depends(get_db)) -> AdminManagementService:
    return AdminManagementService(
        admin_user_repo=AdminUserRepository(db),
        rbac_repo=RbacRepository(db),
        audit_log_repo=AuditLogRepository(db),
    )


def get_rbac_service(db: AsyncSession = Depends(get_db)) -> RbacService:
    return RbacService(RbacRepository(db))


def require_permission(code: str):
    """Return a FastAPI dependency raising `ForbiddenException` unless the
    current admin's effective permissions include `code`."""

    async def _check(
        admin_id: uuid.UUID = Depends(get_current_admin_id),
        rbac_service: RbacService = Depends(get_rbac_service),
    ) -> uuid.UUID:
        if not await rbac_service.has_permission(admin_id, code):
            raise ForbiddenException(f"Missing required permission: {code}")
        return admin_id

    return _check


def get_auth_service_client() -> AuthServiceClient:
    return AuthServiceClient(settings)


def get_admin_sign_in_service(
    db: AsyncSession = Depends(get_db),
    auth_service: AdminAuthService = Depends(get_admin_auth_service),
    auth_client: AuthServiceClient = Depends(get_auth_service_client),
) -> AdminSignInService:
    return AdminSignInService(
        admin_user_repo=AdminUserRepository(db),
        session_repo=AdminSessionRepository(db),
        audit_log_repo=AuditLogRepository(db),
        auth_service=auth_service,
        auth_client=auth_client,
        enrollments=enrollment_sessions,
    )


def get_payment_service_client() -> PaymentServiceClient:
    return PaymentServiceClient(settings)


def get_plan_admin_service(
    db: AsyncSession = Depends(get_db),
    client: PaymentServiceClient = Depends(get_payment_service_client),
) -> PlanAdminService:
    return PlanAdminService(client=client, audit_log_repo=AuditLogRepository(db))


def get_analytics_service_client() -> AnalyticsServiceClient:
    return AnalyticsServiceClient(settings)


def get_usage_service_client() -> UsageServiceClient:
    return UsageServiceClient(settings)


def get_automation_service_client() -> AutomationServiceClient:
    return AutomationServiceClient(settings)


def get_instagram_service_client() -> InstagramServiceClient:
    return InstagramServiceClient(settings)


def get_whatsapp_service_client() -> WhatsAppServiceClient:
    return WhatsAppServiceClient(settings)


def get_notification_service_client() -> NotificationServiceClient:
    return NotificationServiceClient(settings)


def get_audience_resolver_service(
    auth_client: AuthServiceClient = Depends(get_auth_service_client),
    payment_client: PaymentServiceClient = Depends(get_payment_service_client),
    instagram_client: InstagramServiceClient = Depends(get_instagram_service_client),
    usage_client: UsageServiceClient = Depends(get_usage_service_client),
) -> AudienceResolverService:
    return AudienceResolverService(
        auth_client=auth_client, payment_client=payment_client, instagram_client=instagram_client,
        usage_client=usage_client,
    )


def get_notification_admin_service(
    db: AsyncSession = Depends(get_db),
    client: NotificationServiceClient = Depends(get_notification_service_client),
    audience_resolver: AudienceResolverService = Depends(get_audience_resolver_service),
) -> NotificationAdminService:
    return NotificationAdminService(
        client=client, audit_log_repo=AuditLogRepository(db), audience_resolver=audience_resolver,
        campaign_confirmation_threshold=settings.campaign_confirmation_threshold,
    )


def get_entitlement_override_admin_service(
    db: AsyncSession = Depends(get_db),
    client: PaymentServiceClient = Depends(get_payment_service_client),
) -> EntitlementOverrideAdminService:
    return EntitlementOverrideAdminService(client=client, audit_log_repo=AuditLogRepository(db))


def get_user_admin_service(
    db: AsyncSession = Depends(get_db),
    client: AuthServiceClient = Depends(get_auth_service_client),
) -> UserAdminService:
    return UserAdminService(client=client, audit_log_repo=AuditLogRepository(db))


def get_deletion_request_admin_service(
    db: AsyncSession = Depends(get_db),
    client: AuthServiceClient = Depends(get_auth_service_client),
) -> DeletionRequestAdminService:
    return DeletionRequestAdminService(
        client=client,
        audit_log_repo=AuditLogRepository(db),
        operation_repo=AccountDeletionOperationRepository(db),
        settings=settings,
    )


def get_admin_deletion_purge_clients(
    auth_client: AuthServiceClient = Depends(get_auth_service_client),
) -> dict:
    """H1.1a: the manual hard delete's step -> purge-call map — the lock step
    plus the SAME map the account-deletion worker uses
    (`app/services/deletion_plan.py`). A separate dependency so tests can
    substitute fakes without any real peer-service call."""
    return build_admin_purge_clients(settings, auth=auth_client)


def get_restriction_guard() -> RestrictionGuard:
    """H1 / H-2: the manual hard delete's fail-closed check that every gated service enforces account
    restrictions (and, after the lock, reports the user RESTRICTED). Overridable in tests."""
    return RestrictionGuard.from_settings(settings)


def get_user_deletion_service(
    db: AsyncSession = Depends(get_db),
    auth_client: AuthServiceClient = Depends(get_auth_service_client),
    purge_clients: dict = Depends(get_admin_deletion_purge_clients),
    restriction_guard: RestrictionGuard = Depends(get_restriction_guard),
) -> UserDeletionService:
    return UserDeletionService(
        operation_repo=DeletionOperationRepository(db),
        audit_log_repo=AuditLogRepository(db),
        auth_client=auth_client,
        purge_clients=purge_clients,
        restriction_guard=restriction_guard,
    )


def get_feature_catalog_admin_service(
    db: AsyncSession = Depends(get_db),
    client: PaymentServiceClient = Depends(get_payment_service_client),
) -> FeatureCatalogAdminService:
    return FeatureCatalogAdminService(client=client, audit_log_repo=AuditLogRepository(db))


def get_review_service_client() -> ReviewServiceClient:
    return ReviewServiceClient(settings)


def get_gmb_service_client() -> GmbServiceClient:
    return GmbServiceClient(settings)


def get_gmb_fix_resolution_admin_service(
    db: AsyncSession = Depends(get_db),
    client: GmbServiceClient = Depends(get_gmb_service_client),
) -> GmbFixResolutionAdminService:
    """GMB-AUTOFIX M2.5: two-person manual resolution of GMB fixes (proxied to gmb-service, audited here)."""
    return GmbFixResolutionAdminService(client=client, audit_log_repo=AuditLogRepository(db))


def get_review_admin_service(
    db: AsyncSession = Depends(get_db),
    client: ReviewServiceClient = Depends(get_review_service_client),
) -> ReviewAdminService:
    return ReviewAdminService(client=client, audit_log_repo=AuditLogRepository(db))

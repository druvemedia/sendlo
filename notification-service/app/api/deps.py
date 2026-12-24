"""FastAPI dependency wiring for notification-service's routes.

`/internal/*` is called exclusively by admin-service (plan §6a), gated by
`build_admin_service_auth_dependency` (the same admin-identity + acting-
admin-header check every other service's `/internal/*` uses), NOT the
plain `build_service_auth_dependency` auth-service's new contact-info
route uses — that distinction is about who calls IN to this service (only
admin-service, an admin action) vs. who this service calls OUT to
(auth-service, a plain data lookup, no admin involved).

`/notifications/*` (Gate 3) is creator-facing, gated by a real creator JWT
(`get_current_user_id`, same `build_current_user_id_dependency` shape
every other creator-facing route in this codebase uses, e.g. usage-
service's own `get_current_user_id`) — a completely different trust
boundary from either of the two above.
"""

import uuid

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.auth_service_client import AuthServiceClient
from app.clients.instagram_service_client import InstagramServiceClient
from app.clients.payment_service_client import PaymentServiceClient
from app.clients.usage_service_client import UsageServiceClient
from app.core.config import get_settings
from app.db.session import get_db
from app.models.enums import Platform
from app.providers.apns import ApnsProvider
from app.providers.base import PushProvider
from app.providers.email_smtp import SmtpEmailProvider
from app.providers.fcm_android import AndroidPushProvider
from app.providers.in_app import DatabaseInAppProvider
from app.providers.webpush import WebPushProvider
from app.repositories.device_token_repository import DeviceTokenRepository
from app.repositories.in_app_notification_repository import InAppNotificationRepository
from app.repositories.notification_campaign_repository import NotificationCampaignRepository
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from app.repositories.notification_preference_repository import NotificationPreferenceRepository
from app.repositories.notification_rule_repository import NotificationRuleRepository
from app.repositories.notification_template_repository import NotificationTemplateRepository
from app.repositories.notification_template_version_repository import NotificationTemplateVersionRepository
from app.services.admin_purge_service import AdminPurgeService
from app.services.dashboard_service import DashboardService
from app.services.delivery_dispatch_service import DeliveryDispatchService
from app.services.device_token_service import DeviceTokenService
from app.services.in_app_notification_service import InAppNotificationService
from app.services.notification_campaign_service import NotificationCampaignService
from app.services.notification_delivery_service import NotificationDeliveryService
from app.services.notification_preference_service import NotificationPreferenceService
from app.services.notification_realtime import get_realtime_publisher
from app.services.notification_rule_service import NotificationRuleService
from app.services.notification_template_service import NotificationTemplateService
from app.services.rules_engine_service import RulesEngineService
from app.services.scheduled_checks import ScheduledCheckService
from app.services.session_validation import RegistrationSessionGuard
import app.core.account_restriction as account_restriction
from app.core.redis import get_redis_client
from sendlo_shared.exceptions import RateLimitException
from sendlo_shared.logging import get_logger
from sendlo_shared.account_restrictions import require_unrestricted
from sendlo_shared.security import (
    TokenPayload,
    build_admin_service_auth_dependency,
    build_current_token_dependency,
    build_current_user_id_dependency,
)

settings = get_settings()
_logger = get_logger("notification-service.deps")

get_admin_service_caller = build_admin_service_auth_dependency(expected_credential=settings.admin_service_credential)

_get_current_user_id_str = build_current_user_id_dependency(
    secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm, issuer=settings.jwt_issuer,
    audience=settings.jwt_audience,
)


_get_current_token = build_current_token_dependency(
    secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm, issuer=settings.jwt_issuer,
    audience=settings.jwt_audience,
)


async def get_current_user_id(user_id: str = Depends(_get_current_user_id_str)) -> uuid.UUID:
    return uuid.UUID(user_id)


async def get_unrestricted_user_id(user_id: uuid.UUID = Depends(get_current_user_id)) -> uuid.UUID:
    """H1 / M-A (2026-11-24): `get_current_user_id` for routes that create or change user-owned records or trigger an
    external action. A restricted account (open deletion request, locked by a manual hard delete, or deleted within
    auth-service's tombstone window) -> 403 `ACCOUNT_RESTRICTED`; unknown restriction state -> 503 (fail closed).
    Read-only routes and cleanup routes keep `get_current_user_id`."""
    await require_unrestricted(account_restriction.restriction_gate, user_id)
    return user_id


# Singletons: no per-request state, safe to share across requests/workers
# (same pattern as every other service's provider/client singletons, e.g.
# auth-service's `email_sender`/`sms_sender` in `core/external_clients.py`).
email_provider = SmtpEmailProvider(settings)
auth_service_client = AuthServiceClient(settings=settings)
# Gate 5: one stateless network-client instance per platform, keyed the
# same way `DeliveryDispatchService._dispatch_push` selects one off
# `device_token.platform` — safe as process-wide singletons for the same
# reason `email_provider` is (no per-request state; each concrete provider
# reports its own missing-credentials case as a retryable failure rather
# than needing to be constructed differently in dev vs. prod).
push_providers: dict[Platform, PushProvider] = {
    Platform.IOS: ApnsProvider(settings),
    Platform.ANDROID: AndroidPushProvider(settings),
    Platform.WEB: WebPushProvider(settings),
}
# Gate 6: same stateless-network-client singleton reasoning as
# `auth_service_client` above — one instance per peer service, no
# per-request state, shared by every scheduled-poller tick.
payment_service_client = PaymentServiceClient(settings=settings)
usage_service_client = UsageServiceClient(settings=settings)
instagram_service_client = InstagramServiceClient(settings=settings)


def get_notification_template_service(db: AsyncSession = Depends(get_db)) -> NotificationTemplateService:
    return NotificationTemplateService(
        template_repo=NotificationTemplateRepository(db),
        version_repo=NotificationTemplateVersionRepository(db),
        delivery_repo=NotificationDeliveryRepository(db),
        email_provider=email_provider,
    )


def get_notification_rule_service(db: AsyncSession = Depends(get_db)) -> NotificationRuleService:
    return NotificationRuleService(rule_repo=NotificationRuleRepository(db))


def get_notification_delivery_service(db: AsyncSession = Depends(get_db)) -> NotificationDeliveryService:
    return NotificationDeliveryService(
        delivery_repo=NotificationDeliveryRepository(db), push_enabled=settings.push_delivery_enabled
    )


def get_rules_engine_service(db: AsyncSession = Depends(get_db)) -> RulesEngineService:
    return RulesEngineService(
        settings=settings,
        rule_repo=NotificationRuleRepository(db),
        template_repo=NotificationTemplateRepository(db),
        template_version_repo=NotificationTemplateVersionRepository(db),
        delivery_repo=NotificationDeliveryRepository(db),
        preference_repo=NotificationPreferenceRepository(db),
        device_token_repo=DeviceTokenRepository(db),
    )


def get_delivery_dispatch_service(db: AsyncSession = Depends(get_db)) -> DeliveryDispatchService:
    return DeliveryDispatchService(
        settings=settings,
        delivery_repo=NotificationDeliveryRepository(db),
        version_repo=NotificationTemplateVersionRepository(db),
        auth_client=auth_service_client,
        email_provider=email_provider,
        # Request/session-scoped, unlike `email_provider` — this provider
        # writes to the DB via the current session, so it can't be a
        # process-wide singleton (see `app/providers/in_app.py`'s docstring).
        in_app_provider=DatabaseInAppProvider(in_app_repo=InAppNotificationRepository(db)),
        device_token_repo=DeviceTokenRepository(db),
        push_providers=push_providers,
    )


async def get_registration_session_guard(
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    token: TokenPayload = Depends(_get_current_token),
) -> RegistrationSessionGuard:
    """M-A Phase 1: the session check for `POST /notifications/device-tokens`. Runs the first check here,
    before the route writes anything; the route runs the second just before commit. While
    `DEVICE_REGISTRATION_SESSION_CHECK_ENABLED` is off the guard does nothing and auth-service is not called.
    M-A Phase 2: either way the guard carries the token's `sid`, which the registration binds the row to.
    See `app/services/session_validation.py`."""
    try:
        session_id = uuid.UUID(token.sid) if token.sid else None
    except ValueError:
        session_id = None
    if not settings.device_registration_session_check_enabled:
        return RegistrationSessionGuard(client=None, session_id=session_id, user_id=user_id)
    guard = RegistrationSessionGuard(client=auth_service_client, session_id=session_id, user_id=user_id)
    await guard.require_active(stage="before_write")
    return guard


def get_device_token_service(db: AsyncSession = Depends(get_db)) -> DeviceTokenService:
    return DeviceTokenService(device_token_repo=DeviceTokenRepository(db), settings=settings)


async def limit_device_registration(user_id: uuid.UUID = Depends(get_unrestricted_user_id)) -> None:
    """Unified Notifications Phase 0: per-user limit on `POST /notifications/device-tokens`
    (`NOTIFICATION_DEVICE_REGISTER_RATE_LIMIT_PER_MINUTE`, fixed 60 s window). Runs after the
    account-restriction check. Fails OPEN when Redis is unreachable: registration is how a phone
    keeps receiving pushes, and the per-user device cap still bounds what one account can store."""
    if not settings.enable_rate_limit:
        return
    limit = settings.notification_device_register_rate_limit_per_minute
    try:
        limited = await get_redis_client().is_rate_limited(
            f"notification-device-register:user:{user_id}", limit=limit, window_seconds=60
        )
    except Exception as exc:  # noqa: BLE001 - see docstring: fail open, log the type only
        _logger.warning("device_registration_rate_limit.unavailable", extra={"error_type": type(exc).__name__})
        return
    if limited:
        raise RateLimitException(f"Too many device registrations. Limit is {limit} per 60s.")


def get_in_app_notification_service(db: AsyncSession = Depends(get_db)) -> InAppNotificationService:
    # R2: the publisher is a no-op while NOTIFICATIONS_REALTIME_ENABLED is off; when on, a read change is committed
    # with `db.commit` and then announced (see `InAppNotificationService.__init__`).
    return InAppNotificationService(
        in_app_repo=InAppNotificationRepository(db), realtime=get_realtime_publisher(), commit=db.commit
    )


def get_notification_preference_service(db: AsyncSession = Depends(get_db)) -> NotificationPreferenceService:
    return NotificationPreferenceService(preference_repo=NotificationPreferenceRepository(db))


def get_notification_campaign_service(db: AsyncSession = Depends(get_db)) -> NotificationCampaignService:
    return NotificationCampaignService(
        campaign_repo=NotificationCampaignRepository(db),
        delivery_repo=NotificationDeliveryRepository(db),
        template_service=get_notification_template_service(db),
        template_repo=NotificationTemplateRepository(db),
        template_version_repo=NotificationTemplateVersionRepository(db),
    )


def get_dashboard_service(db: AsyncSession = Depends(get_db)) -> DashboardService:
    """Gate 8 — composes the read-only aggregation queries backing
    `/internal/dashboard/*`. Reuses the same `email_provider`/`push_
    providers` singletons every other request-scoped service is built
    from, not a second set of provider instances."""
    return DashboardService(
        settings=settings,
        rule_repo=NotificationRuleRepository(db),
        template_repo=NotificationTemplateRepository(db),
        campaign_repo=NotificationCampaignRepository(db),
        delivery_repo=NotificationDeliveryRepository(db),
        email_provider=email_provider,
        push_providers=push_providers,
    )


def get_admin_purge_service(db: AsyncSession = Depends(get_db)) -> AdminPurgeService:
    """Gate 9 — one step of admin-service's cross-service user hard-delete
    saga. See `app/services/admin_purge_service.py`'s module docstring for
    the full ordering/retention rationale."""
    return AdminPurgeService(
        preference_repo=NotificationPreferenceRepository(db),
        device_token_repo=DeviceTokenRepository(db),
        in_app_repo=InAppNotificationRepository(db),
        delivery_repo=NotificationDeliveryRepository(db),
        campaign_repo=NotificationCampaignRepository(db),
    )


def get_scheduled_check_service() -> ScheduledCheckService:
    """Gate 6 — no DB session needed (the three peer-service HTTP clients
    are the only dependency); constructed fresh per poller tick, same as
    the worker's own `get_rules_engine_service(session)` call right next
    to it."""
    return ScheduledCheckService(
        settings=settings,
        payment_client=payment_service_client,
        usage_client=usage_service_client,
        instagram_client=instagram_service_client,
    )

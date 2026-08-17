"""FastAPI dependency wiring for notification-service's `/internal/*`
routes — called exclusively by admin-service (plan §6a), gated by
`build_admin_service_auth_dependency` (the same admin-identity + acting-
admin-header check every other service's `/internal/*` uses), NOT the
plain `build_service_auth_dependency` auth-service's new contact-info
route uses — that distinction is about who calls IN to this service (only
admin-service, an admin action) vs. who this service calls OUT to
(auth-service, a plain data lookup, no admin involved).
"""

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.auth_service_client import AuthServiceClient
from app.core.config import get_settings
from app.db.session import get_db
from app.providers.email_smtp import SmtpEmailProvider
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from app.repositories.notification_preference_repository import NotificationPreferenceRepository
from app.repositories.notification_rule_repository import NotificationRuleRepository
from app.repositories.notification_template_repository import NotificationTemplateRepository
from app.repositories.notification_template_version_repository import NotificationTemplateVersionRepository
from app.services.delivery_dispatch_service import DeliveryDispatchService
from app.services.notification_delivery_service import NotificationDeliveryService
from app.services.notification_rule_service import NotificationRuleService
from app.services.notification_template_service import NotificationTemplateService
from app.services.rules_engine_service import RulesEngineService
from sendlo_shared.security import build_admin_service_auth_dependency

settings = get_settings()

get_admin_service_caller = build_admin_service_auth_dependency(expected_credential=settings.admin_service_credential)

# Singletons: no per-request state, safe to share across requests/workers
# (same pattern as every other service's provider/client singletons, e.g.
# auth-service's `email_sender`/`sms_sender` in `core/external_clients.py`).
email_provider = SmtpEmailProvider(settings)
auth_service_client = AuthServiceClient(settings=settings)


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
    return NotificationDeliveryService(delivery_repo=NotificationDeliveryRepository(db))


def get_rules_engine_service(db: AsyncSession = Depends(get_db)) -> RulesEngineService:
    return RulesEngineService(
        settings=settings,
        rule_repo=NotificationRuleRepository(db),
        template_repo=NotificationTemplateRepository(db),
        template_version_repo=NotificationTemplateVersionRepository(db),
        delivery_repo=NotificationDeliveryRepository(db),
        preference_repo=NotificationPreferenceRepository(db),
    )


def get_delivery_dispatch_service(db: AsyncSession = Depends(get_db)) -> DeliveryDispatchService:
    return DeliveryDispatchService(
        settings=settings,
        delivery_repo=NotificationDeliveryRepository(db),
        version_repo=NotificationTemplateVersionRepository(db),
        auth_client=auth_service_client,
        email_provider=email_provider,
    )

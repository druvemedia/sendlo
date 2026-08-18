"""FastAPI dependency wiring for payment-service's routes."""

import uuid

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.rabbitmq import event_publisher
from app.core.redis import redis_client
from app.db.session import get_db
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.entitlement_override_repository import EntitlementOverrideRepository
from app.repositories.feature_repository import FeatureRepository
from app.repositories.invoice_repository import InvoiceRepository
from app.repositories.payment_repository import PaymentRepository
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.repositories.webhook_event_repository import WebhookEventRepository
from app.services.billing_health_service import BillingHealthService
from app.services.billing_service import BillingService
from app.services.checkout_service import CheckoutService
from app.services.checkout_session_service import CheckoutSessionService
from app.services.checkout_verify_service import CheckoutVerifyService
from app.services.invoice_service import InvoiceService
from app.services.payment_service import PaymentService
from app.services.plan_service import PlanService
from app.services.razorpay_provider import RazorpayProvider
from app.services.subscription_service import SubscriptionService
from app.services.webhook_service import RazorpayWebhookService
from app.services.admin_plan_service import AdminPlanService
from app.services.admin_purge_service import AdminPurgeService
from app.services.entitlement_override_service import EntitlementOverrideService
from app.services.feature_admin_service import FeatureAdminService
from sendlo_shared.redis import build_rate_limit_dependency
from sendlo_shared.security import (
    build_admin_service_auth_dependency,
    build_current_user_id_dependency,
    build_service_auth_dependency,
)

settings = get_settings()


def get_plan_service(db: AsyncSession = Depends(get_db)) -> PlanService:
    return PlanService(plan_repo=PlanRepository(db))


def get_subscription_service(db: AsyncSession = Depends(get_db)) -> SubscriptionService:
    return SubscriptionService(
        plan_repo=PlanRepository(db),
        subscription_repo=SubscriptionRepository(db),
        audit_log_repo=AuditLogRepository(db),
        razorpay=RazorpayProvider(settings),
        event_publisher=event_publisher,
        settings=settings,
        entitlement_override_repo=EntitlementOverrideRepository(db),
        payment_repo=PaymentRepository(db),
    )


def get_checkout_service(db: AsyncSession = Depends(get_db)) -> CheckoutService:
    return CheckoutService(
        settings=settings,
        plan_repo=PlanRepository(db),
        payment_repo=PaymentRepository(db),
        subscription_service=get_subscription_service(db),
        razorpay=RazorpayProvider(settings),
        redis_client=redis_client,
        audit_log_repo=AuditLogRepository(db),
    )


def get_checkout_verify_service(db: AsyncSession = Depends(get_db)) -> CheckoutVerifyService:
    return CheckoutVerifyService(
        settings=settings, payment_repo=PaymentRepository(db), subscription_repo=SubscriptionRepository(db)
    )


def get_checkout_session_service(db: AsyncSession = Depends(get_db)) -> CheckoutSessionService:
    return CheckoutSessionService(
        payment_repo=PaymentRepository(db),
        subscription_repo=SubscriptionRepository(db),
        plan_repo=PlanRepository(db),
    )


def get_billing_service(db: AsyncSession = Depends(get_db)) -> BillingService:
    return BillingService(
        subscription_repo=SubscriptionRepository(db),
        plan_repo=PlanRepository(db),
        entitlement_override_repo=EntitlementOverrideRepository(db),
    )


def get_billing_health_service(db: AsyncSession = Depends(get_db)) -> BillingHealthService:
    return BillingHealthService(
        webhook_event_repo=WebhookEventRepository(db),
        subscription_repo=SubscriptionRepository(db),
        razorpay=RazorpayProvider(settings),
        settings=settings,
    )


def get_payment_service(db: AsyncSession = Depends(get_db)) -> PaymentService:
    return PaymentService(payment_repo=PaymentRepository(db), audit_log_repo=AuditLogRepository(db))


def get_invoice_service(db: AsyncSession = Depends(get_db)) -> InvoiceService:
    return InvoiceService(
        invoice_repo=InvoiceRepository(db),
        subscription_repo=SubscriptionRepository(db),
        payment_repo=PaymentRepository(db),
    )


def get_webhook_service(db: AsyncSession = Depends(get_db)) -> RazorpayWebhookService:
    return RazorpayWebhookService(
        settings=settings, webhook_event_repo=WebhookEventRepository(db), redis_client=redis_client
    )


_get_current_user_id_str = build_current_user_id_dependency(
    secret_key=settings.jwt_secret_key,
    algorithm=settings.jwt_algorithm,
    issuer=settings.jwt_issuer,
    audience=settings.jwt_audience,
)


async def get_current_user_id(user_id: str = Depends(_get_current_user_id_str)) -> uuid.UUID:
    return uuid.UUID(user_id)


checkout_rate_limiter = build_rate_limit_dependency(
    redis_client, limit=settings.checkout_rate_limit_per_minute, window_seconds=60, scope="checkout"
)


# Gates `app/api/v1/internal_plan.py`, `internal_subscription.py`,
# `internal_payment.py` — the admin-scoped routes consumed only by
# admin-service (see those modules' docstrings for why creator JWT auth
# doesn't apply to them at all).
get_admin_service_caller = build_admin_service_auth_dependency(
    expected_credential=settings.admin_service_credential
)

# Notification Platform project, Gate 6: gates `GET /internal/subscriptions/
# expiring-soon` — notification-service calling payment-service DIRECTLY
# (bypassing admin-service as broker) for its scheduled "subscription
# expiring soon" check, a plain unattended peer-service data read with no
# acting-admin concept, same reasoning `build_service_auth_dependency`'s
# own docstring gives for auth-service's `contact-info` route (Gate 2).
get_service_caller = build_service_auth_dependency(expected_credential=settings.admin_service_credential)


def get_admin_plan_service(db: AsyncSession = Depends(get_db)) -> AdminPlanService:
    return AdminPlanService(
        plan_repo=PlanRepository(db),
        audit_log_repo=AuditLogRepository(db),
        feature_repo=FeatureRepository(db),
        subscription_repo=SubscriptionRepository(db),
        entitlement_override_repo=EntitlementOverrideRepository(db),
        event_publisher=event_publisher,
        subscription_service=get_subscription_service(db),
    )


def get_admin_purge_service(db: AsyncSession = Depends(get_db)) -> AdminPurgeService:
    return AdminPurgeService(
        subscription_repo=SubscriptionRepository(db), entitlement_override_repo=EntitlementOverrideRepository(db)
    )


def get_entitlement_override_service(db: AsyncSession = Depends(get_db)) -> EntitlementOverrideService:
    return EntitlementOverrideService(
        override_repo=EntitlementOverrideRepository(db),
        subscription_repo=SubscriptionRepository(db),
        subscription_service=get_subscription_service(db),
        feature_repo=FeatureRepository(db),
    )


def get_feature_admin_service(db: AsyncSession = Depends(get_db)) -> FeatureAdminService:
    return FeatureAdminService(feature_repo=FeatureRepository(db), audit_log_repo=AuditLogRepository(db))

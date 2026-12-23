"""FastAPI dependency wiring for webhook-service's routes."""

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.redis import redis_client
from app.db.session import get_db
from app.repositories.event_repository import EventRepository
from app.services.admin_purge_service import AdminPurgeService
from app.services.webhook_service import MetaWebhookService
from app.services.whatsapp_requeue_service import WhatsAppRequeueService
from sendlo_shared.security import build_admin_service_auth_dependency

settings = get_settings()


def get_webhook_service(db: AsyncSession = Depends(get_db)) -> MetaWebhookService:
    return MetaWebhookService(
        settings=settings,
        event_repo=EventRepository(db),
        redis_client=redis_client,
    )


# Sendlo V1.1.3: account-deletion purge route (admin-service saga step) —
# the first admin-service -> webhook-service call. Requires
# ADMIN_SERVICE_CREDENTIAL to match admin-service's value (fails closed).
get_admin_service_caller = build_admin_service_auth_dependency(expected_credential=settings.admin_service_credential)


def get_admin_purge_service(db: AsyncSession = Depends(get_db)) -> AdminPurgeService:
    return AdminPurgeService(session=db)


def get_whatsapp_requeue_service(db: AsyncSession = Depends(get_db)) -> WhatsAppRequeueService:
    return WhatsAppRequeueService(event_repo=EventRepository(db), redis_client=redis_client, settings=settings)

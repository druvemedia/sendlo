"""FastAPI dependency wiring for webhook-service's routes."""

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.redis import redis_client
from app.db.session import get_db
from app.repositories.event_repository import EventRepository
from app.services.webhook_service import MetaWebhookService

settings = get_settings()


def get_webhook_service(db: AsyncSession = Depends(get_db)) -> MetaWebhookService:
    return MetaWebhookService(
        settings=settings,
        event_repo=EventRepository(db),
        redis_client=redis_client,
    )

"""FastAPI dependency wiring for whatsapp-service's routes."""

import uuid

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.redis import redis_client
from app.core.whatsapp_client import whatsapp_client
from app.db.session import get_db
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.services.account_service import WhatsAppAccountService
from sendlo_shared.security import build_current_user_id_dependency

settings = get_settings()


def get_account_service(db: AsyncSession = Depends(get_db)) -> WhatsAppAccountService:
    return WhatsAppAccountService(
        accounts_repo=WhatsAppAccountRepository(db),
        whatsapp_client=whatsapp_client,
        redis_client=redis_client,
    )


_get_current_user_id_str = build_current_user_id_dependency(
    secret_key=settings.jwt_secret_key,
    algorithm=settings.jwt_algorithm,
    issuer=settings.jwt_issuer,
    audience=settings.jwt_audience,
)


async def get_current_user_id(user_id: str = Depends(_get_current_user_id_str)) -> uuid.UUID:
    return uuid.UUID(user_id)

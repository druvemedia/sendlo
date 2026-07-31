"""FastAPI dependency wiring for instagram-service's routes."""

import uuid

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.graph_client import graph_client
from app.core.rabbitmq import event_publisher
from app.core.redis import redis_client
from app.db.session import get_db
from app.repositories.creator_media_repository import CreatorMediaRepository
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.media_sync_service import MediaSyncService
from app.services.oauth_service import InstagramOAuthService
from sendlo_shared.security import build_current_user_id_dependency

settings = get_settings()


def get_oauth_service(db: AsyncSession = Depends(get_db)) -> InstagramOAuthService:
    return InstagramOAuthService(
        settings=settings,
        oauth_state_repo=OAuthStateRepository(db),
        instagram_account_repo=InstagramAccountRepository(db),
        graph_client=graph_client,
        redis_client=redis_client,
        event_publisher=event_publisher,
    )


def get_media_sync_service(db: AsyncSession = Depends(get_db)) -> MediaSyncService:
    return MediaSyncService(
        account_repo=InstagramAccountRepository(db),
        media_repo=CreatorMediaRepository(db),
        graph_client=graph_client,
    )


_get_current_user_id_str = build_current_user_id_dependency(
    secret_key=settings.jwt_secret_key,
    algorithm=settings.jwt_algorithm,
    issuer=settings.jwt_issuer,
    audience=settings.jwt_audience,
)


async def get_current_user_id(user_id: str = Depends(_get_current_user_id_str)) -> uuid.UUID:
    return uuid.UUID(user_id)

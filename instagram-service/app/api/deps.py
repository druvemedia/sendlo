"""FastAPI dependency wiring for instagram-service's routes."""

import uuid

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

import app.core.account_restriction as account_restriction
from app.core.config import get_settings
from app.core.graph_client import graph_client
from app.core.rabbitmq import event_publisher
from app.core.redis import redis_client
from app.db.session import get_db
from app.repositories.creator_media_repository import CreatorMediaRepository
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.message_delivery_repository import MessageDeliveryRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.repositories.workflow_execution_repository import WorkflowExecutionRepository
from app.services.admin_purge_service import AdminPurgeService
from app.services.media_sync_service import MediaSyncService
from app.services.oauth_service import InstagramOAuthService
from sendlo_shared.account_restrictions import require_unrestricted
from sendlo_shared.security import (
    build_admin_service_auth_dependency,
    build_current_user_id_dependency,
    build_service_auth_dependency,
)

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


def get_admin_purge_service(db: AsyncSession = Depends(get_db)) -> AdminPurgeService:
    return AdminPurgeService(
        account_repo=InstagramAccountRepository(db),
        execution_repo=WorkflowExecutionRepository(db),
        delivery_repo=MessageDeliveryRepository(db),
        graph_client=graph_client,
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


async def get_unrestricted_user_id(user_id: uuid.UUID = Depends(get_current_user_id)) -> uuid.UUID:
    """H1 / H-A: `get_current_user_id` for routes that create user-owned records or call Meta on the user's
    behalf. A restricted account (open deletion request, locked by a hard delete, or deleted within the tombstone
    window) -> 403 `ACCOUNT_RESTRICTED`; unknown restriction state -> 503 (fail closed)."""
    await require_unrestricted(account_restriction.restriction_gate, user_id)
    return user_id


# Gates `app/api/v1/internal_instagram_account.py` — the admin-scoped
# routes consumed only by admin-service (Super Admin Control Plane
# project). Same shared-secret `ADMIN_SERVICE_CREDENTIAL` pattern already
# used by payment-service/usage-service's `/internal/*` routers;
# instagram-service had zero admin-service integration before this project.
get_admin_service_caller = build_admin_service_auth_dependency(
    expected_credential=settings.admin_service_credential
)

# Notification Platform project, Gate 6: gates `GET /internal/instagram-
# accounts/token-expiring-soon` — notification-service calling instagram-
# service DIRECTLY for its scheduled "IG token expiring soon" check, a
# plain unattended peer-service data read with no acting-admin concept
# (same reasoning as payment-service/usage-service's `get_service_caller`,
# Gate 6).
get_service_caller = build_service_auth_dependency(expected_credential=settings.admin_service_credential)

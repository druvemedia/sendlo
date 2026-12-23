"""FastAPI dependency wiring for whatsapp-service's routes."""

import uuid

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

import app.core.account_restriction as account_restriction
from app.core.config import get_settings
from app.core.redis import redis_client
from app.core.whatsapp_client import whatsapp_client
from app.db.session import get_db
from app.repositories.conversation_message_repository import ConversationMessageRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.repositories.whatsapp_outbound_send_repository import WhatsAppOutboundSendRepository
from app.services.account_service import WhatsAppAccountService
from app.services.admin_purge_service import AdminPurgeService
from app.services.conversation_service import ConversationService
from app.services.inbound_dlq_service import InboundDlqService
from sendlo_shared.account_restrictions import require_unrestricted
from sendlo_shared.redis import RedisClient
from sendlo_shared.security import (
    build_admin_service_auth_dependency,
    build_current_token_dependency,
    build_current_user_id_dependency,
)

settings = get_settings()


def get_account_service(db: AsyncSession = Depends(get_db)) -> WhatsAppAccountService:
    return WhatsAppAccountService(
        accounts_repo=WhatsAppAccountRepository(db),
        whatsapp_client=whatsapp_client,
        redis_client=redis_client,
    )


def get_conversation_service(db: AsyncSession = Depends(get_db)) -> ConversationService:
    return ConversationService(
        session=db,
        accounts_repo=WhatsAppAccountRepository(db),
        conversations_repo=ConversationRepository(db),
        messages_repo=ConversationMessageRepository(db),
        whatsapp_client=whatsapp_client,
        redis_client=redis_client,
        # H3-5-B: only `queue_outbound_send` needs this — `send_reply` and
        # every other existing method on this service are unaffected by its
        # presence, same optionality posture as `whatsapp_client` above.
        outbound_sends_repo=WhatsAppOutboundSendRepository(db),
    )


_get_current_user_id_str = build_current_user_id_dependency(
    secret_key=settings.jwt_secret_key,
    algorithm=settings.jwt_algorithm,
    issuer=settings.jwt_issuer,
    audience=settings.jwt_audience,
)


# The whole token, for the realtime ticket, which has to remember when it expires.
get_current_token = build_current_token_dependency(
    secret_key=settings.jwt_secret_key,
    algorithm=settings.jwt_algorithm,
    issuer=settings.jwt_issuer,
    audience=settings.jwt_audience,
)


async def get_current_user_id(user_id: str = Depends(_get_current_user_id_str)) -> uuid.UUID:
    return uuid.UUID(user_id)


async def get_unrestricted_user_id(user_id: uuid.UUID = Depends(get_current_user_id)) -> uuid.UUID:
    """H1 / H-A: `get_current_user_id` for routes that create user-owned records or queue a Meta call. Restricted
    -> 403 `ACCOUNT_RESTRICTED`; unknown restriction state -> 503 (fail closed)."""
    await require_unrestricted(account_restriction.restriction_gate, user_id)
    return user_id


get_admin_service_caller = build_admin_service_auth_dependency(
    expected_credential=settings.admin_service_credential
)


def get_inbound_dlq_service() -> InboundDlqService:
    return InboundDlqService(rabbitmq_url=settings.rabbitmq_url, queue_name=settings.whatsapp_inbound_queue)


def get_redis_client() -> RedisClient:
    """Overridable in tests via `app.dependency_overrides`, same pattern as
    `get_conversation_service` — the realtime ticket/stream routes (Phase
    1D) need this so tests can point them at an isolated Redis DB instead
    of whatever is live at import time."""
    return redis_client


def get_admin_purge_service(db: AsyncSession = Depends(get_db)) -> AdminPurgeService:
    return AdminPurgeService(
        account_repo=WhatsAppAccountRepository(db),
        conversation_repo=ConversationRepository(db),
        message_repo=ConversationMessageRepository(db),
        redis_client=redis_client,
        # H3-6-P0: must be purged before messages/conversations — see
        # AdminPurgeService's own module docstring for the FK ordering.
        outbound_sends_repo=WhatsAppOutboundSendRepository(db),
        whatsapp_client=whatsapp_client,
    )

"""Tests for `AdminPurgeService` (Phase 1C deletion-saga integration), run
against the real (migrated) `whatsapp` schema and an isolated Redis DB
index — never the live Redis keyspace (see `tests/redis_test_utils.py`).
"""

import uuid
from datetime import datetime, timezone

import pytest

from app.models.enums import MessageDirection
from app.repositories.conversation_message_repository import ConversationMessageRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.services.admin_purge_service import AdminPurgeService
from sendlo_shared.cache import whatsapp_account_cache_key
from sendlo_shared.redis import RedisClient
from tests.redis_test_utils import isolated_redis_url

pytestmark = pytest.mark.asyncio


def _make_service(db_session, redis_client: RedisClient) -> AdminPurgeService:
    return AdminPurgeService(
        account_repo=WhatsAppAccountRepository(db_session),
        conversation_repo=ConversationRepository(db_session),
        message_repo=ConversationMessageRepository(db_session),
        redis_client=redis_client,
    )


async def _seed_full_account(db_session, redis_client: RedisClient):
    account = await WhatsAppAccountRepository(db_session).upsert_by_phone_number_id(
        user_id=uuid.uuid4(),
        waba_id=f"waba-{uuid.uuid4().hex[:8]}",
        phone_number_id=f"phone-{uuid.uuid4().hex[:8]}",
        access_token="fake-token",
        display_phone_number="+1 555-010-0000",
        verified_name="Fake Business",
    )
    await redis_client.set_json(
        whatsapp_account_cache_key(account.phone_number_id),
        {"user_id": str(account.user_id), "whatsapp_account_id": str(account.id), "connected": True},
    )
    conversation = await ConversationRepository(db_session).get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15559998888", contact_name="Jane"
    )
    await ConversationMessageRepository(db_session).create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.INBOUND,
        wa_message_id=f"wamid-{uuid.uuid4().hex[:8]}",
        message_type="text",
        text_body="hi",
        payload={},
        occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    return account


async def test_purge_user_deletes_everything(db_session):
    redis_client = RedisClient(isolated_redis_url())
    await redis_client.client.flushdb()
    account = await _seed_full_account(db_session, redis_client)
    service = _make_service(db_session, redis_client)

    result = await service.purge_user(account.user_id)

    assert result["whatsapp_accounts_found"] == 1
    assert result["whatsapp_accounts_deleted"] == 1
    assert result["conversations_deleted"] == 1
    assert result["conversation_messages_deleted"] == 1
    assert result["account_cache_entries_cleared"] == 1

    assert await WhatsAppAccountRepository(db_session).list_for_user(account.user_id) == []
    assert await ConversationRepository(db_session).count_for_user(account.user_id) == 0
    assert await redis_client.get_json(whatsapp_account_cache_key(account.phone_number_id)) is None
    await redis_client.close()


async def test_purge_user_is_idempotent(db_session):
    """A repeat call for a user with nothing left must be a safe no-op —
    required for saga step retry."""
    redis_client = RedisClient(isolated_redis_url())
    await redis_client.client.flushdb()
    account = await _seed_full_account(db_session, redis_client)
    service = _make_service(db_session, redis_client)

    await service.purge_user(account.user_id)
    second_result = await service.purge_user(account.user_id)

    assert second_result["whatsapp_accounts_found"] == 0
    assert second_result["whatsapp_accounts_deleted"] == 0
    assert second_result["conversations_deleted"] == 0
    assert second_result["conversation_messages_deleted"] == 0
    await redis_client.close()


async def test_purge_user_does_not_touch_other_users_data(db_session):
    redis_client = RedisClient(isolated_redis_url())
    await redis_client.client.flushdb()
    account_a = await _seed_full_account(db_session, redis_client)
    account_b = await _seed_full_account(db_session, redis_client)
    service = _make_service(db_session, redis_client)

    await service.purge_user(account_a.user_id)

    remaining = await WhatsAppAccountRepository(db_session).list_for_user(account_b.user_id)
    assert len(remaining) == 1
    assert remaining[0].id == account_b.id
    await redis_client.close()

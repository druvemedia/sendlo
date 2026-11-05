"""Tests for `AdminPurgeService` (Phase 1C deletion-saga integration), run
against the real (migrated) `whatsapp` schema and an isolated Redis DB
index — never the live Redis keyspace (see `tests/redis_test_utils.py`).
"""

import uuid
from datetime import datetime, timezone

import pytest

from app.models.enums import MessageDirection, OutboundSendStatus, SendFailureCategory
from app.repositories.conversation_message_repository import ConversationMessageRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.repositories.whatsapp_outbound_send_repository import WhatsAppOutboundSendRepository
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
        outbound_sends_repo=WhatsAppOutboundSendRepository(db_session),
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
    assert result["whatsapp_outbound_sends_deleted"] == 0  # this user never queued one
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
    assert second_result["whatsapp_outbound_sends_deleted"] == 0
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


# ----------------------------------------------------------------------
# H3-6-P0 — whatsapp_outbound_sends must be purged before messages/
# conversations, in every status, or purge_user raises an FK IntegrityError.
# ----------------------------------------------------------------------


async def _create_outbound_send(
    db_session, *, user_id: uuid.UUID, conversation_id: uuid.UUID, target_status: OutboundSendStatus
) -> uuid.UUID:
    """Drives a fresh `QUEUED` row to `target_status` via the repository's
    own atomic transitions — same approach as
    `test_conversations_api.py`'s equivalent 5-state fixture helper."""
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await repo.create(
        conversation_id=conversation_id,
        user_id=user_id,
        idempotency_key=f"purge-test-{uuid.uuid4()}",
        text_body="hi",
    )
    if target_status != OutboundSendStatus.QUEUED:
        await repo.claim(send.id)
    if target_status == OutboundSendStatus.SENT:
        await repo.mark_sent(send.id, wa_message_id=f"wamid-{uuid.uuid4().hex[:8]}")
    elif target_status == OutboundSendStatus.FAILED:
        await repo.mark_failed(send.id, category=SendFailureCategory.CONFIRMED_REJECTED_TERMINAL, error="rejected")
    elif target_status == OutboundSendStatus.UNKNOWN:
        await repo.mark_unknown(send.id, reason="worker crashed")
    return send.id


@pytest.mark.parametrize(
    "target_status",
    [
        OutboundSendStatus.QUEUED,
        OutboundSendStatus.SENDING,
        OutboundSendStatus.SENT,
        OutboundSendStatus.FAILED,
        OutboundSendStatus.UNKNOWN,
    ],
)
async def test_purge_user_succeeds_with_an_outbound_send_in_every_status(db_session, target_status):
    """H3-6-P0 regression: before this fix, `purge_user` raised an
    unhandled FK `IntegrityError` for a user with ANY `whatsapp_outbound_sends`
    row — this table has no "safe to keep" status, so all five are covered."""
    redis_client = RedisClient(isolated_redis_url())
    await redis_client.client.flushdb()
    account = await _seed_full_account(db_session, redis_client)
    conversation = await ConversationRepository(db_session).get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15559998888", contact_name="Jane"
    )
    outbound_send_id = await _create_outbound_send(
        db_session, user_id=account.user_id, conversation_id=conversation.id, target_status=target_status
    )
    service = _make_service(db_session, redis_client)

    result = await service.purge_user(account.user_id)  # must not raise IntegrityError

    assert result["whatsapp_outbound_sends_deleted"] == 1
    assert result["conversations_deleted"] == 1
    assert await WhatsAppOutboundSendRepository(db_session).get_by_id(outbound_send_id) is None
    assert await ConversationRepository(db_session).count_for_user(account.user_id) == 0
    await redis_client.close()


async def test_purge_user_does_not_delete_another_users_outbound_sends(db_session):
    """Item 9: purging one user's outbound sends must never touch another
    user's rows, regardless of status."""
    redis_client = RedisClient(isolated_redis_url())
    await redis_client.client.flushdb()
    account_a = await _seed_full_account(db_session, redis_client)
    account_b = await _seed_full_account(db_session, redis_client)
    conversation_a = await ConversationRepository(db_session).get_or_create(
        user_id=account_a.user_id, whatsapp_account_id=account_a.id, contact_wa_id="15559998888", contact_name="Jane"
    )
    conversation_b = await ConversationRepository(db_session).get_or_create(
        user_id=account_b.user_id, whatsapp_account_id=account_b.id, contact_wa_id="15559998888", contact_name="Jane"
    )
    outbound_send_a = await _create_outbound_send(
        db_session, user_id=account_a.user_id, conversation_id=conversation_a.id, target_status=OutboundSendStatus.QUEUED
    )
    outbound_send_b = await _create_outbound_send(
        db_session, user_id=account_b.user_id, conversation_id=conversation_b.id, target_status=OutboundSendStatus.QUEUED
    )
    service = _make_service(db_session, redis_client)

    await service.purge_user(account_a.user_id)

    assert await WhatsAppOutboundSendRepository(db_session).get_by_id(outbound_send_a) is None
    remaining = await WhatsAppOutboundSendRepository(db_session).get_by_id(outbound_send_b)
    assert remaining is not None
    assert remaining.user_id == account_b.user_id
    await redis_client.close()


# ---------------------------------------------------------------------------
# Sendlo V1.1.3
# ---------------------------------------------------------------------------
async def test_phone_number_ids_are_resolvable_before_purge_and_gone_after(db_session):
    redis_client = RedisClient(isolated_redis_url())
    await redis_client.client.flushdb()
    account = await _seed_full_account(db_session, redis_client)
    service = _make_service(db_session, redis_client)

    assert await service.list_phone_number_ids(account.user_id) == [account.phone_number_id]
    result = await service.purge_user(account.user_id)
    assert result["meta_token_revocation"] == "not_supported_by_integration"
    assert await service.list_phone_number_ids(account.user_id) == []
    await redis_client.close()


async def test_cache_failure_now_fails_the_purge_before_anything_is_deleted(db_session):
    """Previously best-effort and AFTER the row deletes (a retry could never
    fix a stale cache entry). Now: strict, first — nothing is deleted."""
    redis_client = RedisClient(isolated_redis_url())
    await redis_client.client.flushdb()
    account = await _seed_full_account(db_session, redis_client)
    service = _make_service(db_session, redis_client)

    async def broken_delete(key):
        raise ConnectionError("redis down")

    redis_client.delete = broken_delete
    with pytest.raises(ConnectionError):
        await service.purge_user(account.user_id)
    assert await WhatsAppAccountRepository(db_session).list_for_user(account.user_id) != []
    assert await ConversationRepository(db_session).count_for_user(account.user_id) == 1
    await redis_client.close()

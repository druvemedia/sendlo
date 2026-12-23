"""Abuse limits on queueing replies (WA-2, audit S-6), through the real API."""

import asyncio
import uuid
from contextlib import contextmanager

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

import app.services.send_limits as send_limits
from app.api.deps import get_conversation_service
from app.core.config import Settings, get_settings
from app.db.session import database, get_db
from app.main import app
from app.models.whatsapp_outbound_send import WhatsAppOutboundSend
from app.repositories.conversation_message_repository import ConversationMessageRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.repositories.whatsapp_outbound_send_repository import WhatsAppOutboundSendRepository
from app.services.conversation_service import ConversationService
from sendlo_shared.redis import RedisClient
from sendlo_shared.security import create_access_token
from tests.redis_test_utils import isolated_redis_url


@pytest.fixture
def limits(monkeypatch):
    """Set the three limits; anything not given is off."""

    def set_limits(*, conversation: int = 0, user: int = 0, number: int = 0) -> None:
        values = {
            "whatsapp_send_limit_per_conversation_per_minute": conversation,
            "whatsapp_send_limit_per_user_per_minute": user,
            "whatsapp_send_limit_per_number_per_day": number,
        }
        monkeypatch.setattr(send_limits, "get_settings", lambda: get_settings().model_copy(update=values))

    return set_limits


@contextmanager
def _client(redis_client):
    def override(db: AsyncSession = Depends(get_db)) -> ConversationService:
        return ConversationService(
            session=db,
            accounts_repo=WhatsAppAccountRepository(db),
            conversations_repo=ConversationRepository(db),
            messages_repo=ConversationMessageRepository(db),
            redis_client=redis_client,
            outbound_sends_repo=WhatsAppOutboundSendRepository(db),
        )

    app.dependency_overrides[get_conversation_service] = override
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()


def _seed(user_id: uuid.UUID, *, numbers: int = 1, conversations: int = 1) -> list[uuid.UUID]:
    async def run() -> list[uuid.UUID]:
        ids = []
        async with database.session_scope() as session:
            for _ in range(numbers):
                account = await WhatsAppAccountRepository(session).upsert_by_phone_number_id(
                    user_id=user_id,
                    waba_id=f"waba-{uuid.uuid4().hex[:8]}",
                    phone_number_id=f"phone-{uuid.uuid4().hex[:8]}",
                    access_token="fake-token",
                    display_phone_number=None,
                    verified_name=None,
                )
                for index in range(conversations):
                    conversation = await ConversationRepository(session).get_or_create(
                        user_id=user_id,
                        whatsapp_account_id=account.id,
                        contact_wa_id=f"1555000{index}",
                        contact_name=None,
                    )
                    ids.append(conversation.id)
        await database.dispose()
        return ids

    return asyncio.run(run())


def _count_rows(user_id: uuid.UUID) -> int:
    async def run() -> int:
        async with database.session_scope() as session:
            count = await session.scalar(
                select(func.count()).select_from(WhatsAppOutboundSend).where(WhatsAppOutboundSend.user_id == user_id)
            )
        await database.dispose()
        return count

    return asyncio.run(run())


def _send(client, user_id: uuid.UUID, conversation_id: uuid.UUID, key: str | None = None):
    settings = get_settings()
    token = create_access_token(
        subject=str(user_id),
        secret_key=settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
        session_id=str(uuid.uuid4()),
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
    )
    return client.post(
        f"/api/v1/whatsapp/conversations/{conversation_id}/messages",
        json={"text": "hello", "idempotency_key": key or str(uuid.uuid4())},
        headers={"Authorization": f"Bearer {token}"},
    )


@pytest.fixture
def user_id() -> uuid.UUID:
    return uuid.uuid4()


def test_conversation_limit_stops_new_sends_but_not_retries_or_other_conversations(limits, user_id):
    first, second = _seed(user_id, conversations=2)
    limits(conversation=2)
    key = str(uuid.uuid4())
    with _client(RedisClient(isolated_redis_url())) as client:
        assert _send(client, user_id, first, key).status_code == 201
        assert _send(client, user_id, first).status_code == 201

        refused = _send(client, user_id, first)
        assert refused.status_code == 429
        assert refused.json()["success"] is False

        for _ in range(3):  # a retry of a send that is already queued
            assert _send(client, user_id, first, key).status_code == 201
        assert _send(client, user_id, second).status_code == 201
    assert _count_rows(user_id) == 3  # the refused send left nothing behind


def test_user_limit_covers_all_conversations_but_not_other_users(limits, user_id):
    ids, other_user = _seed(user_id, numbers=3), uuid.uuid4()
    (other_conversation,) = _seed(other_user)
    limits(user=2)
    with _client(RedisClient(isolated_redis_url())) as client:
        assert [_send(client, user_id, conversation).status_code for conversation in ids] == [201, 201, 429]
        assert _send(client, other_user, other_conversation).status_code == 201


def test_number_limit_covers_all_conversations_of_that_number_only(limits, user_id):
    ids = _seed(user_id, conversations=3)
    (on_other_number,) = _seed(user_id)
    limits(number=2)
    with _client(RedisClient(isolated_redis_url())) as client:
        assert [_send(client, user_id, conversation).status_code for conversation in ids] == [201, 201, 429]
        assert _send(client, user_id, on_other_number).status_code == 201


def test_someone_elses_conversation_does_not_use_up_a_limit(limits, user_id):
    (conversation,) = _seed(user_id)
    limits(conversation=1, number=1)
    with _client(RedisClient(isolated_redis_url())) as client:
        assert _send(client, uuid.uuid4(), conversation).status_code == 404
        assert _send(client, user_id, conversation).status_code == 201


def test_zero_turns_a_limit_off(limits, user_id):
    (conversation,) = _seed(user_id)
    limits()
    with _client(RedisClient(isolated_redis_url())) as client:
        assert {_send(client, user_id, conversation).status_code for _ in range(25)} == {201}


@pytest.mark.parametrize("failure", [ConnectionError("down"), "hang"])
def test_redis_outage_does_not_stop_replies(limits, user_id, monkeypatch, failure):
    class UnavailableRedis:
        async def is_rate_limited(self, *_args, **_kwargs):
            if failure == "hang":
                await asyncio.sleep(60)
            raise failure

    (conversation,) = _seed(user_id)
    limits(conversation=1, user=1, number=1)
    monkeypatch.setattr(send_limits, "_REDIS_TIMEOUT_SECONDS", 0.2)
    with _client(UnavailableRedis()) as client:
        assert [_send(client, user_id, conversation).status_code for _ in range(2)] == [201, 201]


def test_defaults_are_on_and_negative_values_are_refused():
    settings = Settings()
    assert settings.whatsapp_send_limit_per_conversation_per_minute == 20
    assert settings.whatsapp_send_limit_per_user_per_minute == 60
    assert settings.whatsapp_send_limit_per_number_per_day == 5000
    with pytest.raises(ValueError):
        Settings(WHATSAPP_SEND_LIMIT_PER_USER_PER_MINUTE=-1)


def test_a_limit_the_admin_saved_replaces_the_default_at_once(limits, user_id):
    """WA-3: saved limits are read for every send, so no restart is needed."""
    from sqlalchemy import delete

    from app.models.send_limit_settings import SendLimitSettings
    from app.services.send_limits import save_send_limits

    def save(**values) -> None:
        async def run():
            async with database.session_scope() as session:
                await session.execute(delete(SendLimitSettings))
                if values:
                    await save_send_limits(session, updated_by="admin-1", **values)
            await database.dispose()

        asyncio.run(run())

    (conversation,) = _seed(user_id)
    limits(conversation=1)
    try:
        with _client(RedisClient(isolated_redis_url())) as client:
            save(per_conversation_per_minute=3, per_user_per_minute=0, per_number_per_day=0)
            assert [_send(client, user_id, conversation).status_code for _ in range(4)] == [201, 201, 201, 429]
    finally:
        save()

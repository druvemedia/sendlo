"""Service-layer tests for `WhatsAppAccountService`, run against the real
(migrated) `whatsapp` schema with a `FakeWhatsAppClient` standing in for
the Cloud API.
"""

import uuid

import pytest

from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.services.account_service import WhatsAppAccountService
from app.services.whatsapp_client import WhatsAppCredentialsInvalidError
from sendlo_shared.cache import WhatsAppAccountCacheEntry, whatsapp_account_cache_key
from sendlo_shared.exceptions import ConflictException, NotFoundException
from sendlo_shared.redis import RedisClient
from tests.fake_whatsapp_client import FakeWhatsAppClient
from tests.redis_test_utils import isolated_redis_url

pytestmark = pytest.mark.asyncio


def _make_service(db_session, whatsapp_client=None, redis_client=None) -> WhatsAppAccountService:
    return WhatsAppAccountService(
        accounts_repo=WhatsAppAccountRepository(db_session),
        whatsapp_client=whatsapp_client or FakeWhatsAppClient(),
        redis_client=redis_client,
    )


async def test_connect_validates_credentials_and_persists_account(db_session):
    service = _make_service(db_session)
    user_id = uuid.uuid4()

    account = await service.connect(
        user_id=user_id,
        waba_id="waba-123",
        phone_number_id="phone-123",
        access_token="fake-system-user-token",
    )

    assert account.user_id == user_id
    assert account.waba_id == "waba-123"
    assert account.phone_number_id == "phone-123"
    assert account.display_phone_number == "+1 555-010-0000"
    assert account.verified_name == "Fake Business"
    assert account.connected is True


async def test_connect_rejects_invalid_credentials_without_persisting(db_session):
    client = FakeWhatsAppClient(should_reject_credentials=True)
    service = _make_service(db_session, client)
    user_id = uuid.uuid4()

    with pytest.raises(WhatsAppCredentialsInvalidError):
        await service.connect(
            user_id=user_id,
            waba_id="waba-123",
            phone_number_id="phone-bad",
            access_token="bad-token",
        )

    accounts = await service.list_accounts(user_id=user_id)
    assert accounts == []


async def test_second_user_cannot_connect_already_connected_number(db_session):
    """The core ownership rule: phone number X is actively connected to
    user A; user B connecting the same X must be rejected, not silently
    reassigned."""
    shared_client = FakeWhatsAppClient()
    owner_service = _make_service(db_session, shared_client)
    owner_id = uuid.uuid4()
    owned_account = await owner_service.connect(
        user_id=owner_id, waba_id="waba-shared", phone_number_id="phone-shared", access_token="owner-token"
    )

    intruder_service = _make_service(db_session, shared_client)
    intruder_id = uuid.uuid4()

    with pytest.raises(ConflictException):
        await intruder_service.connect(
            user_id=intruder_id,
            waba_id="waba-shared",
            phone_number_id="phone-shared",
            access_token="intruder-token",
        )

    still_owned = await WhatsAppAccountRepository(db_session).get_by_id(owned_account.id)
    assert still_owned.user_id == owner_id
    assert still_owned.connected is True


async def test_owner_reconnecting_own_number_still_works(db_session):
    client = FakeWhatsAppClient()
    service = _make_service(db_session, client)
    user_id = uuid.uuid4()

    first_account = await service.connect(
        user_id=user_id, waba_id="waba-1", phone_number_id="phone-reconnect", access_token="token-1"
    )
    second_account = await service.connect(
        user_id=user_id, waba_id="waba-1", phone_number_id="phone-reconnect", access_token="token-2"
    )

    assert second_account.id == first_account.id
    assert second_account.connected is True


async def test_owner_reconnecting_own_disconnected_number_still_works(db_session):
    """The same-owner path must keep working even after an explicit
    disconnect — WA-1 (C2) only blocks a DIFFERENT user's reconnect."""
    client = FakeWhatsAppClient()
    service = _make_service(db_session, client)
    user_id = uuid.uuid4()

    account = await service.connect(
        user_id=user_id, waba_id="waba-1", phone_number_id="phone-owner-redisconnect", access_token="token-1"
    )
    await service.disconnect(user_id=user_id, account_id=account.id)

    reconnected = await service.connect(
        user_id=user_id, waba_id="waba-1", phone_number_id="phone-owner-redisconnect", access_token="token-2"
    )

    assert reconnected.id == account.id
    assert reconnected.connected is True


async def test_different_user_cannot_reconnect_a_disconnected_number(db_session):
    """WA-1 (C2): the actual gap the audit found — a DISCONNECTED number
    must not silently change owners. Before this fix, this reassigned the
    account row to the new user while leaving its existing conversations
    attributed to the old owner (cross-tenant exposure)."""
    shared_client = FakeWhatsAppClient()
    original_owner_id = uuid.uuid4()
    owner_service = _make_service(db_session, shared_client)
    original_account = await owner_service.connect(
        user_id=original_owner_id,
        waba_id="waba-1",
        phone_number_id="phone-cross-user-reconnect",
        access_token="token-1",
    )
    await owner_service.disconnect(user_id=original_owner_id, account_id=original_account.id)

    new_user_id = uuid.uuid4()
    new_user_service = _make_service(db_session, shared_client)

    with pytest.raises(ConflictException):
        await new_user_service.connect(
            user_id=new_user_id,
            waba_id="waba-1",
            phone_number_id="phone-cross-user-reconnect",
            access_token="token-2",
        )

    # The blocked attempt must not have mutated the existing row at all.
    accounts = await owner_service.list_accounts(user_id=original_owner_id)
    assert accounts[0].id == original_account.id
    assert accounts[0].connected is False
    assert accounts[0].user_id == original_owner_id


async def test_disconnect_marks_account_disconnected(db_session):
    client = FakeWhatsAppClient()
    service = _make_service(db_session, client)
    user_id = uuid.uuid4()
    account = await service.connect(
        user_id=user_id, waba_id="waba-1", phone_number_id="phone-disconnect", access_token="token"
    )

    await service.disconnect(user_id=user_id, account_id=account.id)

    accounts = await service.list_accounts(user_id=user_id)
    assert accounts[0].connected is False


async def test_disconnect_rejects_other_users_account(db_session):
    service = _make_service(db_session)
    owner_id = uuid.uuid4()
    account = await service.connect(
        user_id=owner_id, waba_id="waba-1", phone_number_id="phone-owned", access_token="token"
    )

    with pytest.raises(NotFoundException):
        await service.disconnect(user_id=uuid.uuid4(), account_id=account.id)


async def test_connect_writes_the_account_resolution_cache(db_session):
    """webhook-service's outbox worker resolves inbound messages against
    this exact cache entry — connect must populate it, not just the DB row."""
    redis_client = RedisClient(isolated_redis_url())
    await redis_client.client.flushdb()
    service = _make_service(db_session, redis_client=redis_client)
    user_id = uuid.uuid4()

    account = await service.connect(
        user_id=user_id, waba_id="waba-cache-1", phone_number_id="phone-cache-1", access_token="token"
    )

    cached = await redis_client.get_json(whatsapp_account_cache_key("phone-cache-1"))
    entry = WhatsAppAccountCacheEntry.model_validate(cached)
    assert entry.user_id == str(user_id)
    assert entry.whatsapp_account_id == str(account.id)
    assert entry.connected is True
    await redis_client.close()


async def test_disconnect_updates_the_account_resolution_cache_to_disconnected(db_session):
    redis_client = RedisClient(isolated_redis_url())
    await redis_client.client.flushdb()
    service = _make_service(db_session, redis_client=redis_client)
    user_id = uuid.uuid4()
    account = await service.connect(
        user_id=user_id, waba_id="waba-cache-2", phone_number_id="phone-cache-2", access_token="token"
    )

    await service.disconnect(user_id=user_id, account_id=account.id)

    cached = await redis_client.get_json(whatsapp_account_cache_key("phone-cache-2"))
    entry = WhatsAppAccountCacheEntry.model_validate(cached)
    assert entry.connected is False
    await redis_client.close()


async def test_delete_for_user_removes_the_account_row(db_session):
    """Deletion saga step (Phase 1C) — see `AdminPurgeService.purge_user`."""
    service = _make_service(db_session)
    user_id = uuid.uuid4()
    await service.connect(user_id=user_id, waba_id="waba-1", phone_number_id="phone-purge-1", access_token="token")

    deleted = await WhatsAppAccountRepository(db_session).delete_for_user(user_id)

    assert deleted == 1
    assert await service.list_accounts(user_id=user_id) == []


async def test_delete_for_user_is_a_safe_no_op_when_nothing_to_delete(db_session):
    deleted = await WhatsAppAccountRepository(db_session).delete_for_user(uuid.uuid4())
    assert deleted == 0

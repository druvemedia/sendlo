"""The Redis routing cache can always be rebuilt from `whatsapp_accounts` (audit I-3)."""

import asyncio
import contextlib
import uuid

import pytest
import pytest_asyncio
import redis.exceptions
from sqlalchemy import delete

from app.db.session import database
from app.models.whatsapp_account import WhatsAppAccount
from app.repositories.conversation_message_repository import ConversationMessageRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.repositories.whatsapp_outbound_send_repository import WhatsAppOutboundSendRepository
from app.services import account_cache
from app.services.account_cache import reconcile_account_cache, sync_account_mapping
from app.services.account_service import WhatsAppAccountService
from app.services.admin_purge_service import AdminPurgeService
from app.workers import rebuild_whatsapp_account_cache, whatsapp_inbound_consumer
from sendlo_shared.cache import whatsapp_account_cache_key
from sendlo_shared.redis import RedisClient
from tests.fake_whatsapp_client import FakeWhatsAppClient
from tests.redis_test_utils import isolated_redis_url

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def cache():
    client = RedisClient(isolated_redis_url())
    await client.client.flushdb()
    yield client
    await client.close()


@pytest_asyncio.fixture
async def accounts():
    created: list[uuid.UUID] = []

    async def make(*, connected=True) -> WhatsAppAccount:
        async with database.session_scope() as session:
            repo = WhatsAppAccountRepository(session)
            account = await repo.upsert_by_phone_number_id(
                user_id=uuid.uuid4(), waba_id="waba", phone_number_id=f"pn-{uuid.uuid4().hex}", access_token="t",
                display_phone_number=None, verified_name=None,
            )
            if not connected:
                await repo.disconnect(account)
        created.append(account.id)
        return account

    yield make
    async with database.session_scope() as session:
        await session.execute(delete(WhatsAppAccount).where(WhatsAppAccount.id.in_(created)))
    await database.dispose()


async def _cached(cache, account):
    return await cache.get_json(whatsapp_account_cache_key(account.phone_number_id))


def _expected(account, *, connected=True):
    return {"user_id": str(account.user_id), "whatsapp_account_id": str(account.id), "connected": connected}


async def test_reconcile_rebuilds_a_wiped_cache_and_then_has_nothing_to_do(cache, accounts, monkeypatch):
    monkeypatch.setattr(account_cache, "_BATCH_SIZE", 2)
    connected = [await accounts() for _ in range(4)]
    disconnected = await accounts(connected=False)

    assert (await reconcile_account_cache(database, cache))["repaired"] >= 5
    for account in connected:
        assert await _cached(cache, account) == _expected(account)
    assert await _cached(cache, disconnected) == _expected(disconnected, connected=False)
    assert (await reconcile_account_cache(database, cache))["repaired"] == 0


async def test_reconcile_replaces_stale_and_unreadable_entries_only(cache, accounts):
    stale, broken, fine = await accounts(), await accounts(), await accounts()
    await reconcile_account_cache(database, cache)
    await cache.set_json(whatsapp_account_cache_key(stale.phone_number_id), _expected(stale, connected=False))
    await cache.client.set(whatsapp_account_cache_key(broken.phone_number_id), "{oops")

    assert (await reconcile_account_cache(database, cache))["repaired"] == 2
    for account in (stale, broken, fine):
        assert await _cached(cache, account) == _expected(account)


async def test_consumer_loop_survives_a_redis_outage_and_repairs_afterwards(cache, accounts, monkeypatch):
    account = await accounts()
    real, calls = cache.client.mget, {"n": 0}

    async def flaky(keys):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise redis.exceptions.ConnectionError("down")
        return await real(keys)

    monkeypatch.setattr(cache.client, "mget", flaky)
    monkeypatch.setattr(whatsapp_inbound_consumer, "redis_client", cache)
    task = asyncio.create_task(whatsapp_inbound_consumer._reconcile_account_cache_forever(0.05))
    async with asyncio.timeout(5):
        while await _cached(cache, account) is None:
            await asyncio.sleep(0.02)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert await _cached(cache, account) == _expected(account)


async def test_rebuild_command(cache, accounts, monkeypatch):
    account = await accounts()
    monkeypatch.setattr(rebuild_whatsapp_account_cache, "redis_client", RedisClient(isolated_redis_url()))
    monkeypatch.setattr(rebuild_whatsapp_account_cache, "configure_logging", lambda *a, **k: None)
    assert (await rebuild_whatsapp_account_cache.rebuild())["repaired"] >= 1
    assert await _cached(cache, account) == _expected(account)


async def test_disconnect_is_done_even_when_redis_is_down_then_reconciled(cache, accounts, monkeypatch):
    account = await accounts()
    await reconcile_account_cache(database, cache)

    async def down(*args, **kwargs):
        raise redis.exceptions.ConnectionError("down")

    with monkeypatch.context() as patch:
        patch.setattr(cache, "set_json", down)
        async with database.session_scope() as session:
            await WhatsAppAccountService(
                accounts_repo=WhatsAppAccountRepository(session), whatsapp_client=FakeWhatsAppClient(), redis_client=cache
            ).disconnect(user_id=account.user_id, account_id=account.id)
    async with database.session_scope() as session:
        assert (await session.get(WhatsAppAccount, account.id)).connected is False
    await reconcile_account_cache(database, cache)
    assert await _cached(cache, account) == _expected(account, connected=False)


async def test_entry_is_written_only_after_the_account_is_committed(cache, accounts, monkeypatch):
    """The consumer drops a message whose account it can't find, so an entry must never precede its row."""
    account = await accounts(connected=False)
    real, visible = cache.set_json, []

    async def spy(key, value, **kwargs):
        async with database.session_scope() as other:
            visible.append((await other.get(WhatsAppAccount, account.id)).connected)
        await real(key, value, **kwargs)

    monkeypatch.setattr(cache, "set_json", spy)
    async with database.session_scope() as session:
        await WhatsAppAccountService(
            accounts_repo=WhatsAppAccountRepository(session), whatsapp_client=FakeWhatsAppClient(), redis_client=cache
        ).connect(user_id=account.user_id, waba_id="waba", phone_number_id=account.phone_number_id, access_token="t2")
    assert visible == [True]


async def test_repair_during_a_purge_cannot_bring_the_entry_back(cache, accounts):
    account = await accounts()
    async with database.session_scope() as purge:
        await AdminPurgeService(
            account_repo=WhatsAppAccountRepository(purge), conversation_repo=ConversationRepository(purge),
            message_repo=ConversationMessageRepository(purge), redis_client=cache,
            outbound_sends_repo=WhatsAppOutboundSendRepository(purge),
        ).purge_user(account.user_id)

        async def repair():
            async with database.session_scope() as session:
                return await sync_account_mapping(session, cache, account.id)

        task = asyncio.create_task(repair())
        await asyncio.sleep(0.2)
        assert not task.done()  # waits for the purge instead of writing
    assert await task is False
    assert await _cached(cache, account) is None

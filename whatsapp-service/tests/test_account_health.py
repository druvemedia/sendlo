"""WA-3: token check, WABA subscription, connection health and their recovery. The real `WhatsAppClient` against a
stateful fake of Meta's API (`tests/fake_meta.py`), real PostgreSQL."""

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.db.session import database
from app.models.enums import AccountHealth
from app.models.whatsapp_account import WhatsAppAccount
from app.repositories.conversation_message_repository import ConversationMessageRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.repositories.whatsapp_outbound_send_repository import WhatsAppOutboundSendRepository
from app.services import admin_purge_service
from app.services.account_health import check_due_accounts
from app.services.account_service import RECHECKS_PER_HOUR, WhatsAppAccountService
from app.services.admin_purge_service import AdminPurgeService
from app.services.whatsapp_client import WhatsAppCredentialsInvalidError
from sendlo_shared.exceptions import (
    ConflictException,
    ExternalServiceException,
    NotFoundException,
    RateLimitException,
    ValidationException,
)
from sendlo_shared.redis import RedisClient
from tests.fake_meta import APP_ID, OTHER_APP_ID, SCOPES, FakeMeta, managed_settings
from tests.redis_test_utils import isolated_redis_url

pytestmark = pytest.mark.asyncio


class Gate:
    def __init__(self, restricted: set[str] | None = frozenset()) -> None:
        self.restricted = restricted

    async def restricted_set(self):
        return self.restricted


@pytest_asyncio.fixture(autouse=True)
async def _clean():
    # `check_due_accounts` looks at every account; these tests need theirs to be the only ones due.
    async with database.session_scope() as session:
        for account in await session.scalars(select(WhatsAppAccount).where(WhatsAppAccount.connected)):
            account.connected = False
    yield
    async with database.session_scope() as session:
        await session.execute(delete(WhatsAppAccount).where(WhatsAppAccount.waba_id.startswith("wa3-")))
    await database.dispose()


@pytest.fixture
def meta() -> FakeMeta:
    return FakeMeta()


class World:
    """One customer: ids that exist at the fake Meta, and the service as the API uses it."""

    def __init__(self, meta: FakeMeta, **token_data) -> None:
        self.meta, self.client, self.settings = meta, meta.client(), managed_settings()
        self.user_id = uuid.uuid4()
        self.waba, self.number, self.token = (f"wa3-{kind}-{uuid.uuid4().hex[:8]}" for kind in ("waba", "pn", "token"))
        meta.add_account(self.waba, self.number, self.token, **token_data)

    async def service(self, call, *, redis=None):
        async with database.session_scope() as session:
            service = WhatsAppAccountService(
                accounts_repo=WhatsAppAccountRepository(session), whatsapp_client=self.client,
                redis_client=redis, settings=self.settings,
            )
            return await call(service)

    async def connect(self, **changes) -> WhatsAppAccount:
        values = {"waba_id": self.waba, "phone_number_id": self.number, "access_token": self.token, **changes}
        return await self.service(lambda s: s.connect(user_id=self.user_id, **values))

    async def disconnect(self) -> None:
        account = await self.stored()
        await self.service(lambda s: s.disconnect(user_id=self.user_id, account_id=account.id))

    async def stored(self) -> WhatsAppAccount | None:
        async with database.session_scope() as session:
            return await session.scalar(select(WhatsAppAccount).where(WhatsAppAccount.phone_number_id == self.number))

    async def make_due(self) -> None:
        async with database.session_scope() as session:
            account = await session.get(WhatsAppAccount, (await self.stored()).id)
            account.health_next_check_at = datetime.now(timezone.utc) - timedelta(seconds=1)

    async def run_checks(self, gate=None) -> int:
        return await check_due_accounts(database, self.client, self.settings, gate or Gate())


# --- Connecting -------------------------------------------------------------------------------------------------


async def test_connect_subscribes_sendlos_app_and_verifies_it_with_meta(meta):
    world = World(meta)
    account = await world.connect()

    assert meta.subscribed[world.waba] == {APP_ID}
    assert (account.auth_status, account.subscription_status, account.health) == ("OK", "SUBSCRIBED", "HEALTHY")
    # Verified by reading the subscription back, not by trusting the answer to the POST.
    assert [m for m, path in meta.calls if path.endswith("/subscribed_apps")] == ["GET", "POST", "GET"]
    hours_until_next = (account.health_next_check_at - datetime.now(timezone.utc)).total_seconds() / 3600
    assert 5 < hours_until_next < 7


async def test_an_existing_subscription_is_not_repeated(meta):
    world = World(meta)
    meta.subscribed[world.waba] = {APP_ID, OTHER_APP_ID}
    assert (await world.connect()).health == AccountHealth.HEALTHY
    assert meta.count("POST", "/subscribed_apps") == 0


@pytest.mark.parametrize(
    ("token_data", "changes", "code"),
    [
        ({"app_id": OTHER_APP_ID}, {}, "WRONG_APP"),
        ({"scopes": SCOPES[:1]}, {}, "MISSING_PERMISSION"),
        ({"scopes": SCOPES[1:]}, {}, "MISSING_PERMISSION"),
        ({"granular_scopes": [{"scope": SCOPES[0], "target_ids": ["another-waba"]}]}, {}, "MISSING_PERMISSION"),
        ({}, {"waba_id": "wa3-unknown-waba"}, "MISSING_PERMISSION"),
        ({}, {"phone_number_id": "wa3-foreign-number"}, "WRONG_NUMBER"),
    ],
)
async def test_unusable_credentials_are_refused_before_anything_is_stored_or_subscribed(meta, token_data, changes, code):
    world = World(meta, **token_data)
    with pytest.raises(ValidationException) as caught:
        await world.connect(**changes)
    assert caught.value.errors[0]["code"] == code
    assert await world.stored() is None
    assert meta.count("POST", "") == 0


async def test_a_token_limited_to_this_waba_is_accepted(meta):
    world = World(meta)
    meta.tokens[world.token]["granular_scopes"] = [{"scope": s, "target_ids": [world.waba]} for s in SCOPES]
    assert (await world.connect()).health == AccountHealth.HEALTHY


async def test_an_invalid_token_is_refused_like_before(meta):
    world = World(meta)
    with pytest.raises(WhatsAppCredentialsInvalidError):
        await world.connect(access_token="wa3-expired")
    assert await world.stored() is None


async def test_the_number_is_found_on_a_later_page(meta):
    world = World(meta)
    meta.page_size = 1
    meta.numbers[world.waba] = ["a", "b", world.number]
    assert (await world.connect()).health == AccountHealth.HEALTHY


async def test_without_a_configured_app_connecting_works_as_before(meta):
    world = World(meta)
    world.client.meta_app_id = None
    account = await world.connect()
    assert (account.auth_status, account.subscription_status) == ("UNKNOWN", "UNKNOWN")
    assert account.health_next_check_at is None
    assert [path for _, path in meta.calls] == [f"/{world.number}"]
    assert await world.run_checks() == 0


async def test_wrong_credentials_of_sendlos_own_app_are_not_blamed_on_the_customer(meta):
    world = World(meta)
    meta.failures[("GET", "/debug_token")] = httpx.Response(400, json={"error": {"code": 190, "message": "x"}})
    with pytest.raises(ExternalServiceException) as caught:
        await world.connect()
    assert not isinstance(caught.value, (ValidationException, WhatsAppCredentialsInvalidError))

    meta.failures.clear()
    await world.connect()
    meta.failures[("GET", "/debug_token")] = httpx.Response(400, json={"error": {"code": 190, "message": "x"}})
    await world.make_due()
    await world.run_checks()
    assert (await world.stored()).health == AccountHealth.HEALTHY


# --- Failure and recovery ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("no route"),
        httpx.ReadTimeout("slow"),
        httpx.Response(500, json={"error": {"code": 2}}),
        httpx.Response(429, json={}),
        httpx.Response(400, json={"error": {"code": 80007}}),
        httpx.Response(200, text="not json"),
    ],
)
async def test_a_passing_subscription_failure_leaves_the_account_connected_and_is_finished_later(meta, failure):
    world = World(meta)
    meta.failures[("POST", "/subscribed_apps")] = failure
    account = await world.connect()
    assert account.connected
    assert (account.subscription_status, account.health, account.health_failures) == ("PENDING", "PENDING", 1)
    assert account.health_next_check_at < datetime.now(timezone.utc) + timedelta(minutes=2)

    assert await world.run_checks() == 0  # not due yet
    meta.failures.clear()
    await world.make_due()
    assert await world.run_checks() == 1
    stored = await world.stored()
    assert (stored.health, stored.health_failures) == (AccountHealth.HEALTHY, 0)


async def test_repeated_failures_wait_longer_each_time_up_to_an_hour(meta):
    world = World(meta)
    meta.failures[("GET", "/subscribed_apps")] = httpx.ConnectError("down")
    await world.connect()
    waits = []
    for _ in range(8):
        await world.make_due()
        await world.run_checks()
        account = await world.stored()
        waits.append(round((account.health_next_check_at - account.health_checked_at).total_seconds()))
    assert waits == [120, 240, 480, 960, 1920, 3600, 3600, 3600]


async def test_a_refused_subscription_needs_the_customer_and_recovers_after_they_fix_it(meta):
    world = World(meta)
    meta.failures[("POST", "/subscribed_apps")] = httpx.Response(403, json={"error": {"code": 200}})
    account = await world.connect()
    assert (account.subscription_status, account.health) == ("FAILED", "ACTION_REQUIRED")
    assert account.health_error_code == 200

    meta.failures.clear()
    rechecked = await world.service(lambda s: s.recheck(user_id=world.user_id, account_id=account.id))
    assert (rechecked.health, rechecked.health_error_code) == (AccountHealth.HEALTHY, None)


async def test_a_success_answer_meta_does_not_confirm_is_not_called_subscribed(meta):
    world = World(meta)
    meta.failures[("POST", "/subscribed_apps")] = httpx.Response(200, json={"success": True})  # but nothing happens
    assert (await world.connect()).subscription_status == "PENDING"


async def test_a_crash_right_after_connecting_is_completed_by_the_worker(meta):
    world = World(meta)
    async with database.session_scope() as session:
        await WhatsAppAccountRepository(session).upsert_by_phone_number_id(
            user_id=world.user_id, waba_id=world.waba, phone_number_id=world.number, access_token=world.token,
            display_phone_number=None, verified_name=None, credentials_checked=True,
        )
    assert (await world.stored()).health == AccountHealth.PENDING
    await world.make_due()
    await world.run_checks()
    assert (await world.stored()).health == AccountHealth.HEALTHY


async def test_accounts_connected_before_wa3_are_checked_and_subscribed(meta):
    world = World(meta)
    async with database.session_scope() as session:
        account = await WhatsAppAccountRepository(session).upsert_by_phone_number_id(
            user_id=world.user_id, waba_id=world.waba, phone_number_id=world.number, access_token=world.token,
            display_phone_number=None, verified_name=None,
        )
        account.connected_at = None  # as the migration leaves them
    assert (await world.stored()).health == AccountHealth.UNKNOWN
    assert await world.run_checks() == 1
    assert (await world.stored()).health == AccountHealth.HEALTHY


async def test_a_lost_subscription_is_restored(meta):
    world = World(meta)
    await world.connect()
    meta.subscribed[world.waba].clear()
    await world.make_due()
    await world.run_checks()
    assert meta.subscribed[world.waba] == {APP_ID}
    assert (await world.stored()).health == AccountHealth.HEALTHY


async def test_a_revoked_token_is_reported_and_never_used_to_subscribe(meta):
    world = World(meta)
    await world.connect()
    meta.tokens[world.token]["is_valid"] = False
    meta.calls.clear()
    await world.make_due()
    await world.run_checks()
    stored = await world.stored()
    assert (stored.auth_status, stored.health) == ("INVALID_TOKEN", "ACTION_REQUIRED")
    assert [path for _, path in meta.calls] == ["/debug_token"]


async def test_an_outage_at_meta_does_not_change_what_is_known(meta):
    world = World(meta)
    await world.connect()
    meta.failures[("GET", "")] = httpx.ConnectError("down")
    await world.make_due()
    await world.run_checks()
    stored = await world.stored()
    assert (stored.health, stored.health_failures) == (AccountHealth.HEALTHY, 1)


# --- Races and isolation ----------------------------------------------------------------------------------------


async def test_a_result_for_old_credentials_never_overwrites_a_reconnection(meta):
    world = World(meta)
    await world.connect()
    old_token, world.token = world.token, f"wa3-token-{uuid.uuid4().hex}"
    meta.tokens[world.token] = dict(meta.tokens[old_token])
    meta.tokens[old_token]["is_valid"] = False
    await world.make_due()

    async def reconnect_meanwhile(method, path):
        meta.on_call = None
        await world.connect()

    meta.on_call = reconnect_meanwhile
    await world.run_checks()  # started with the old, now invalid token
    assert (await world.stored()).health == AccountHealth.HEALTHY


async def test_a_result_after_a_disconnect_is_dropped(meta):
    world = World(meta)
    await world.connect()
    before = (await world.stored()).health_checked_at
    await world.make_due()

    async def disconnect_meanwhile(method, path):
        meta.on_call = None
        await world.disconnect()

    meta.on_call = disconnect_meanwhile
    await world.run_checks()
    stored = await world.stored()
    assert (stored.health, stored.health_checked_at) == (AccountHealth.DISCONNECTED, before)


async def test_two_workers_check_a_due_account_once(meta):
    world = World(meta)
    await world.connect()
    await world.make_due()
    assert sorted(await asyncio.gather(world.run_checks(), world.run_checks())) == [0, 1]


async def test_one_failing_account_does_not_stop_the_others(meta, monkeypatch):
    first, second = World(meta), World(meta)
    for world in (first, second):
        await world.connect()
        await world.make_due()
    original = first.client.inspect_token

    async def broken_for_the_first(token):
        if token == first.token:
            raise RuntimeError("bug")
        return await original(token)

    before = (await second.stored()).health_checked_at
    monkeypatch.setattr(first.client, "inspect_token", broken_for_the_first)
    assert await first.run_checks() == 2
    assert (await second.stored()).health_checked_at > before


async def test_restricted_owners_and_unknown_restriction_state_cause_no_calls(meta):
    world = World(meta)
    await world.connect()
    await world.make_due()
    meta.calls.clear()
    assert await world.run_checks(Gate({str(world.user_id)})) == 0
    assert await world.run_checks(Gate(None)) == 0
    assert meta.calls == []
    assert await world.run_checks() == 1


async def test_disconnecting_keeps_the_waba_subscribed_so_messages_can_be_held(meta):
    world = World(meta)
    await world.connect()
    await world.disconnect()
    assert meta.subscribed[world.waba] == {APP_ID}
    await world.make_due()
    meta.calls.clear()
    assert await world.run_checks() == 0
    assert meta.calls == []


# --- Owner actions ----------------------------------------------------------------------------------------------


async def test_recheck_is_for_the_owner_of_a_connected_account_and_limited(meta):
    world = World(meta)
    account = await world.connect()
    redis = RedisClient(isolated_redis_url())

    def recheck(user_id):
        return world.service(lambda s: s.recheck(user_id=user_id, account_id=account.id), redis=redis)

    with pytest.raises(NotFoundException):
        await recheck(uuid.uuid4())
    for _ in range(RECHECKS_PER_HOUR):
        await recheck(world.user_id)
    with pytest.raises(RateLimitException):
        await recheck(world.user_id)
    await world.disconnect()
    with pytest.raises(ConflictException):
        await recheck(world.user_id)
    await redis.close()


async def _purge(world: World) -> dict:
    async with database.session_scope() as session:
        redis = RedisClient(isolated_redis_url())
        try:
            return await AdminPurgeService(
                account_repo=WhatsAppAccountRepository(session), conversation_repo=ConversationRepository(session),
                message_repo=ConversationMessageRepository(session), redis_client=redis,
                outbound_sends_repo=WhatsAppOutboundSendRepository(session), whatsapp_client=world.client,
            ).purge_user(world.user_id)
        finally:
            await redis.close()


async def test_purging_a_user_unsubscribes_unless_someone_else_uses_the_waba(meta):
    alone, sharing, neighbour = World(meta), World(meta), World(meta)
    neighbour.waba = sharing.waba
    meta.numbers[sharing.waba].append(neighbour.number)
    for world in (alone, sharing, neighbour):
        await world.connect()

    assert (await _purge(alone))["webhook_unsubscribed"] == 1
    assert meta.subscribed[alone.waba] == set()
    assert (await _purge(sharing))["webhook_unsubscribed"] == 0
    assert meta.subscribed[sharing.waba] == {APP_ID}


async def test_a_failing_unsubscribe_never_blocks_a_purge(meta):
    world = World(meta)
    await world.connect()
    meta.failures[("DELETE", "/subscribed_apps")] = httpx.ConnectError("down")
    result = await _purge(world)
    assert (result["webhook_unsubscribe_failed"], result["whatsapp_accounts_deleted"]) == (1, 1)


async def test_a_slow_meta_cannot_hold_a_purge_longer_than_the_total_limit(meta, monkeypatch):
    first = World(meta)
    worlds = [first, World(meta), World(meta), World(meta)]
    for world in worlds:
        world.user_id = first.user_id
        await world.connect()

    async def never_answers(access_token):
        await asyncio.sleep(60)

    monkeypatch.setattr(first.client, "inspect_token", never_answers)
    monkeypatch.setattr(admin_purge_service, "_UNSUBSCRIBE_TIMEOUT_SECONDS", 0.4)
    monkeypatch.setattr(admin_purge_service, "_UNSUBSCRIBE_TOTAL_SECONDS", 0.6)
    started = asyncio.get_running_loop().time()
    result = await _purge(first)
    assert asyncio.get_running_loop().time() - started < 1.2  # four WABAs, one after another, would need 1.6
    assert (result["webhook_unsubscribe_failed"], result["whatsapp_accounts_deleted"]) == (4, 4)


# --- Secrets ----------------------------------------------------------------------------------------------------


async def test_tokens_and_metas_texts_never_reach_logs_or_errors(meta, caplog):
    caplog.set_level(logging.DEBUG)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # as `configure_logging(protect_credentials=True)` does
    world = World(meta)
    for failure in (httpx.ConnectError(f"GET /debug_token?input_token={world.token}"), httpx.Response(
        400, json={"error": {"code": 190, "message": f"Malformed access token {world.token}"}}
    )):
        meta.failures[("GET", "/debug_token")] = failure
        with pytest.raises(ExternalServiceException) as caught:
            await world.connect()
        assert world.token not in str(caught.value)
        assert caught.value.__cause__ is None
    output = caplog.text + "".join(str(record.__dict__) for record in caplog.records)
    assert world.token not in output and "sendlo-app-secret" not in output

"""H1 / H-A (2026-11-24): instagram-service's background workers that call
Meta with an owner's stored token — token refresh, profile refresh and media
URL refresh — make no call for a restricted owner (open deletion request,
locked by a manual hard delete, or deleted within auth-service's tombstone
window), and nothing at all while restriction state is unknown.

Before this, those three workers bypassed `MetaCallGuard`, so a token for a
restricted or deleted owner kept being renewed.

Real Postgres + RabbitMQ (the workers publish events), Meta faked and
recording, the gate stubbed at its `restricted_set()` (the only method the
workers use; the real gate is covered in `test_instagram_connect_deletion_restriction.py`).
Pre-existing due rows are pushed out of the window first, as in the other
worker tests, so only this test's rows are processed.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from sqlalchemy import delete

import app.core.account_restriction as account_restriction
from app.core.config import get_settings
from app.db.session import database
from app.models.creator_media import CreatorMedia
from app.models.instagram_account import InstagramAccount
from app.repositories.creator_media_repository import CreatorMediaRepository
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.workers import media_url_refresh_worker, profile_refresh_worker, token_refresh_worker
from sendlo_shared.redis import RedisClient
from tests.fake_graph_client import FakeInstagramGraphClient

pytestmark = pytest.mark.asyncio

#: Every row these tests commit, removed after each test (a skipped restricted owner's account would otherwise stay
#: "due" in the shared test database and leak into other tests' table-wide queries).
_CREATED_ACCOUNTS: list[uuid.UUID] = []
_CREATED_MEDIA: list[uuid.UUID] = []


class StubGate:
    def __init__(self, restricted: set[str] | None) -> None:
        self.restricted = restricted

    async def restricted_set(self):
        return None if self.restricted is None else set(self.restricted)


class RecordingGraph(FakeInstagramGraphClient):
    def __init__(self) -> None:
        super().__init__()
        self.detail_tokens: list[str] = []

    async def get_instagram_account_details(self, *, access_token: str) -> dict:
        self.detail_tokens.append(access_token)
        return await super().get_instagram_account_details(access_token=access_token)


@pytest_asyncio.fixture(autouse=True)
async def _isolated(monkeypatch):
    await token_refresh_worker.rabbitmq_client.connect()
    monkeypatch.setattr(token_refresh_worker, "redis_client", RedisClient(get_settings().redis_url))
    settings = get_settings()
    now = datetime.now(timezone.utc)
    async with database.session_scope() as session:
        accounts = InstagramAccountRepository(session)
        for account in await accounts.get_by_token_expiring_before(
                now + timedelta(days=settings.token_refresh_before_expiry_days)):
            account.token_expires_at = now + timedelta(days=365)
        for account in await accounts.get_by_profile_refresh_due(
                now - timedelta(hours=settings.profile_refresh_interval_hours)):
            account.profile_refreshed_at = now
        for media in await CreatorMediaRepository(session).get_by_media_url_refresh_due(now, limit=10_000):
            media.media_url_refreshed_at = now
        await session.flush()
    yield
    async with database.session_scope() as session:
        if _CREATED_MEDIA:
            await session.execute(delete(CreatorMedia).where(CreatorMedia.id.in_(list(_CREATED_MEDIA))))
        if _CREATED_ACCOUNTS:
            await session.execute(delete(InstagramAccount).where(InstagramAccount.id.in_(list(_CREATED_ACCOUNTS))))
    _CREATED_MEDIA.clear()
    _CREATED_ACCOUNTS.clear()
    await token_refresh_worker.redis_client.close()
    await token_refresh_worker.rabbitmq_client.close()
    await database.dispose()


@pytest.fixture
def graph(monkeypatch) -> RecordingGraph:
    fake = RecordingGraph()
    for worker in (token_refresh_worker, profile_refresh_worker, media_url_refresh_worker):
        monkeypatch.setattr(worker, "graph_client", fake)
    return fake


def _gate(monkeypatch, restricted: set[str] | None) -> None:
    monkeypatch.setattr(account_restriction, "restriction_gate", StubGate(restricted))


async def _account(*, token: str, expires_in_days: float = 1.0, profile_refreshed_at=None):
    async with database.session_scope() as session:
        repo = InstagramAccountRepository(session)
        account = await repo.upsert_by_instagram_user_id(
            user_id=uuid.uuid4(), instagram_user_id=f"ig-{uuid.uuid4().hex[:10]}", access_token=token)
        account.token_expires_at = datetime.now(timezone.utc) + timedelta(days=expires_in_days)
        account.profile_refreshed_at = profile_refreshed_at
        await repo.save(account)
        _CREATED_ACCOUNTS.append(account.id)
        return account.id, account.user_id


async def _get(account_id):
    async with database.session_scope() as session:
        return await InstagramAccountRepository(session).get_by_id(account_id)


async def _media(account_id) -> uuid.UUID:
    async with database.session_scope() as session:
        repo = CreatorMediaRepository(session)
        media = await repo.upsert_by_platform_media_id(
            creator_id=uuid.uuid4(), instagram_account_id=account_id, platform_media_id=f"m-{uuid.uuid4().hex[:10]}",
            caption="c", media_type="IMAGE", media_url="https://stale.example.com/old", thumbnail_url=None,
            permalink="https://instagram.com/p/x", like_count=0, comments_count=0, payload={"id": "x"})
        media.media_url_refreshed_at = None
        await repo.save(media)
        _CREATED_MEDIA.append(media.id)
        return media.id, media.platform_media_id


async def _get_media(media_id):
    async with database.session_scope() as session:
        return await CreatorMediaRepository(session).get_by_id(media_id)


# ----------------------------------------------------------------------------------------------- token refresh
async def test_token_refresh_skips_a_restricted_owner_and_still_refreshes_everyone_else(monkeypatch, graph):
    restricted_token, active_token = f"tok-restricted-{uuid.uuid4().hex[:6]}", f"tok-active-{uuid.uuid4().hex[:6]}"
    restricted_id, restricted_owner = await _account(token=restricted_token)
    await _account(token=active_token)
    before = (await _get(restricted_id)).token_expires_at
    _gate(monkeypatch, {str(restricted_owner)})

    attempted = await token_refresh_worker.run_once(settings=get_settings())

    assert attempted == 1  # skipped owners aren't counted, so the worker can still go to sleep
    assert graph.refresh_calls == [active_token]  # Meta was asked to renew the active owner's token only
    restricted = await _get(restricted_id)
    assert restricted.token_expires_at == before and restricted.connected is True  # untouched, not renewed
    assert restricted.access_token == restricted_token


async def test_token_refresh_does_nothing_while_restriction_state_is_unknown(monkeypatch, graph):
    account_id, _ = await _account(token=f"tok-{uuid.uuid4().hex[:6]}")
    before = (await _get(account_id)).token_expires_at
    _gate(monkeypatch, None)

    assert await token_refresh_worker.run_once(settings=get_settings()) == 0
    assert graph.refresh_calls == [] and (await _get(account_id)).token_expires_at == before


# --------------------------------------------------------------------------------------------- profile refresh
async def test_profile_refresh_skips_a_restricted_owner(monkeypatch, graph):
    restricted_id, restricted_owner = await _account(token=f"tok-restricted-{uuid.uuid4().hex[:6]}")
    active_id, _ = await _account(token=f"tok-active-{uuid.uuid4().hex[:6]}")
    _gate(monkeypatch, {str(restricted_owner)})

    attempted = await profile_refresh_worker.run_once(settings=get_settings())

    assert attempted == 1
    assert all("restricted" not in token for token in graph.detail_tokens) and len(graph.detail_tokens) == 1
    assert (await _get(restricted_id)).profile_refreshed_at is None
    assert (await _get(active_id)).profile_refreshed_at is not None


async def test_profile_refresh_does_nothing_while_restriction_state_is_unknown(monkeypatch, graph):
    account_id, _ = await _account(token=f"tok-{uuid.uuid4().hex[:6]}")
    _gate(monkeypatch, None)

    assert await profile_refresh_worker.run_once(settings=get_settings()) == 0
    assert graph.detail_tokens == [] and (await _get(account_id)).profile_refreshed_at is None


# ------------------------------------------------------------------------------------------- media URL refresh
async def test_media_url_refresh_makes_no_meta_call_for_a_restricted_owner_and_pushes_the_row_back(monkeypatch, graph):
    restricted_account, restricted_owner = await _account(token=f"tok-restricted-{uuid.uuid4().hex[:6]}")
    active_account, _ = await _account(token=f"tok-active-{uuid.uuid4().hex[:6]}")
    restricted_media, restricted_platform_id = await _media(restricted_account)
    active_media, active_platform_id = await _media(active_account)
    _gate(monkeypatch, {str(restricted_owner)})

    await media_url_refresh_worker.run_once(settings=get_settings())

    assert graph.get_media_url_fields_calls == [active_platform_id]
    skipped = await _get_media(restricted_media)
    assert skipped.media_url == "https://stale.example.com/old"  # not refreshed …
    assert skipped.media_url_refreshed_at is not None  # … but pushed back, so it can't hog the batch
    assert (await _get_media(active_media)).media_url != "https://stale.example.com/old"


async def test_media_url_refresh_does_nothing_while_restriction_state_is_unknown(monkeypatch, graph):
    account_id, _ = await _account(token=f"tok-{uuid.uuid4().hex[:6]}")
    media_id, _ = await _media(account_id)
    _gate(monkeypatch, None)

    assert await media_url_refresh_worker.run_once(settings=get_settings()) == 0
    assert graph.get_media_url_fields_calls == [] and (await _get_media(media_id)).media_url_refreshed_at is None

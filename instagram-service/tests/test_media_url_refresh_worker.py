"""End-to-end tests for `media_url_refresh_worker`, against real Postgres.
Meta itself is faked via `FakeInstagramGraphClient` swapped in for the
worker's module-level `graph_client` singleton — same reasoning as
`test_profile_refresh_worker.py`/`test_token_refresh_worker.py`.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.db.session import database
from app.repositories.creator_media_repository import CreatorMediaRepository
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.workers import media_url_refresh_worker
from sendlo_shared.exceptions import ExternalServiceException

from tests.fake_graph_client import FakeInstagramGraphClient


@pytest_asyncio.fixture(autouse=True)
async def _isolate_from_preexisting_media():
    """`run_once` processes every due media row table-wide, by design — same
    as production. `media_url_refreshed_at` being a brand-new nullable
    column means every media row synced before this feature existed starts
    out "due" — `test_profile_refresh_worker.py` hit exactly this failure
    mode for real once (corrupted a real connected account's profile data)
    before its own equivalent fixture existed; applying the same fix here
    pre-emptively rather than waiting to reproduce it.
    """
    async with database.session_scope() as session:
        repo = CreatorMediaRepository(session)
        now = datetime.now(timezone.utc)
        for media in await repo.get_by_media_url_refresh_due(now, limit=10_000):
            media.media_url_refreshed_at = now
        await session.flush()

    yield
    await database.dispose()


@pytest_asyncio.fixture
async def fake_graph_client(monkeypatch):
    fake = FakeInstagramGraphClient()
    monkeypatch.setattr(media_url_refresh_worker, "graph_client", fake)
    return fake


async def _create_account(*, connected: bool = True) -> uuid.UUID:
    async with database.session_scope() as session:
        repo = InstagramAccountRepository(session)
        account = await repo.upsert_by_instagram_user_id(
            user_id=uuid.uuid4(),
            instagram_user_id=f"ig-{uuid.uuid4().hex[:8]}",
            access_token="fake-ig-token",
        )
        if not connected:
            await repo.disconnect(account)
        return account.id


async def _create_media(
    *, instagram_account_id: uuid.UUID, media_url_refreshed_at=None, platform_media_id: str | None = None
) -> uuid.UUID:
    async with database.session_scope() as session:
        repo = CreatorMediaRepository(session)
        media = await repo.upsert_by_platform_media_id(
            creator_id=uuid.uuid4(),
            instagram_account_id=instagram_account_id,
            platform_media_id=platform_media_id or f"media-{uuid.uuid4().hex[:8]}",
            caption="original caption",
            media_type="IMAGE",
            media_url="https://stale.example.com/old",
            thumbnail_url=None,
            permalink="https://instagram.com/p/abc123",
            like_count=42,
            comments_count=3,
            payload={"id": platform_media_id or "x", "caption": "original caption"},
        )
        media.media_url_refreshed_at = media_url_refreshed_at
        await repo.save(media)
        return media.id


async def _fetch(media_id: uuid.UUID):
    async with database.session_scope() as session:
        return await CreatorMediaRepository(session).get_by_id(media_id)


@pytest.mark.asyncio
async def test_run_once_refreshes_never_refreshed_media(fake_graph_client):
    account_id = await _create_account()
    media_id = await _create_media(instagram_account_id=account_id, media_url_refreshed_at=None)

    processed = await media_url_refresh_worker.run_once(settings=get_settings())

    assert processed >= 1
    media = await _fetch(media_id)
    assert media.media_url.startswith("https://fresh.example.com/")
    assert media.media_url != "https://stale.example.com/old"
    assert media.media_url_refreshed_at is not None


@pytest.mark.asyncio
async def test_run_once_ignores_recently_refreshed_media(fake_graph_client):
    account_id = await _create_account()
    media_id = await _create_media(
        instagram_account_id=account_id,
        media_url_refreshed_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )

    await media_url_refresh_worker.run_once(settings=get_settings())

    media = await _fetch(media_id)
    assert media.media_url == "https://stale.example.com/old"  # untouched


@pytest.mark.asyncio
async def test_run_once_treats_stale_but_old_media_as_due(fake_graph_client):
    settings = get_settings()
    account_id = await _create_account()
    older_than_interval = datetime.now(timezone.utc) - timedelta(
        hours=settings.media_url_refresh_interval_hours + 1
    )
    media_id = await _create_media(instagram_account_id=account_id, media_url_refreshed_at=older_than_interval)

    await media_url_refresh_worker.run_once(settings=settings)

    media = await _fetch(media_id)
    assert media.media_url.startswith("https://fresh.example.com/")


@pytest.mark.asyncio
async def test_refresh_preserves_metadata_and_identity(fake_graph_client):
    account_id = await _create_account()
    media_id = await _create_media(instagram_account_id=account_id, media_url_refreshed_at=None)
    before = await _fetch(media_id)

    await media_url_refresh_worker.run_once(settings=get_settings())

    after = await _fetch(media_id)
    assert after.id == before.id
    assert after.platform_media_id == before.platform_media_id
    assert after.caption == before.caption
    assert after.media_type == before.media_type
    assert after.permalink == before.permalink
    assert after.like_count == before.like_count
    assert after.comments_count == before.comments_count
    assert after.payload == before.payload


@pytest.mark.asyncio
async def test_refresh_does_not_create_duplicate_row(fake_graph_client):
    account_id = await _create_account()
    await _create_media(
        instagram_account_id=account_id, media_url_refreshed_at=None, platform_media_id="fixed-media-id"
    )

    await media_url_refresh_worker.run_once(settings=get_settings())

    async with database.session_scope() as session:
        stored = await CreatorMediaRepository(session).get_by_platform_media_id("fixed-media-id")
        assert stored is not None  # single row, upsert-by-id semantics unaffected


@pytest.mark.asyncio
async def test_run_once_advances_timestamp_sooner_after_failure_than_success(fake_graph_client):
    """The core failure-timing requirement: a failed refresh must become
    due again after `media_url_refresh_failure_retry_minutes`, not the
    full `media_url_refresh_interval_hours` — distinct from a successful
    refresh, and distinct from `profile_refresh_worker`'s simpler
    same-interval-either-way behavior.
    """
    settings = get_settings()
    fake_graph_client.raise_on_get_media_url_fields = ExternalServiceException("Meta API 500")
    account_id = await _create_account()
    media_id = await _create_media(instagram_account_id=account_id, media_url_refreshed_at=None)

    before = datetime.now(timezone.utc)
    await media_url_refresh_worker.run_once(settings=settings)

    media = await _fetch(media_id)
    assert media.media_url == "https://stale.example.com/old"  # left in place, not wiped
    assert media.media_url_refreshed_at is not None

    seconds_until_next_due = (
        media.media_url_refreshed_at
        + timedelta(hours=settings.media_url_refresh_interval_hours)
        - before
    ).total_seconds()
    expected_seconds = settings.media_url_refresh_failure_retry_minutes * 60
    assert abs(seconds_until_next_due - expected_seconds) < 5  # small tolerance for test runtime


@pytest.mark.asyncio
async def test_run_once_does_not_hot_loop_on_permanent_failure(fake_graph_client):
    """A media item that fails every single time must not stay perpetually
    "due" within the same short window real retries would use — otherwise
    `run_once` never returns 0 and `run_forever` never sleeps. Simulated
    here by asserting the item is NOT immediately due again right after
    failing (the retry window is real, just shorter than a success's).
    """
    settings = get_settings()
    fake_graph_client.raise_on_get_media_url_fields = ExternalServiceException("permanently broken")
    account_id = await _create_account()
    await _create_media(instagram_account_id=account_id, media_url_refreshed_at=None)

    await media_url_refresh_worker.run_once(settings=settings)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=settings.media_url_refresh_interval_hours)
    async with database.session_scope() as session:
        still_due = await CreatorMediaRepository(session).get_by_media_url_refresh_due(cutoff, limit=10_000)
    assert len(still_due) == 0


@pytest.mark.asyncio
async def test_run_once_skips_disconnected_account_without_erroring(fake_graph_client):
    account_id = await _create_account(connected=False)
    media_id = await _create_media(instagram_account_id=account_id, media_url_refreshed_at=None)

    processed = await media_url_refresh_worker.run_once(settings=get_settings())

    assert processed >= 1
    media = await _fetch(media_id)
    assert media.media_url == "https://stale.example.com/old"  # left untouched, not overwritten with fake data
    assert media.media_url_refreshed_at is not None  # still advanced, so it doesn't hot-loop
    assert fake_graph_client.get_media_url_fields_calls == []  # never actually called for this one


@pytest.mark.asyncio
async def test_run_once_handles_multiple_accounts_independently(fake_graph_client):
    account_a = await _create_account()
    account_b = await _create_account()
    media_a = await _create_media(instagram_account_id=account_a, media_url_refreshed_at=None)
    media_b = await _create_media(instagram_account_id=account_b, media_url_refreshed_at=None)

    processed = await media_url_refresh_worker.run_once(settings=get_settings())

    assert processed >= 2
    refreshed_a = await _fetch(media_a)
    refreshed_b = await _fetch(media_b)
    assert refreshed_a.media_url.startswith("https://fresh.example.com/")
    assert refreshed_b.media_url.startswith("https://fresh.example.com/")


@pytest.mark.asyncio
async def test_run_once_respects_batch_size(fake_graph_client):
    account_id = await _create_account()
    for _ in range(5):
        await _create_media(instagram_account_id=account_id, media_url_refreshed_at=None)

    settings = get_settings().model_copy(update={"media_url_refresh_batch_size": 2})
    processed = await media_url_refresh_worker.run_once(settings=settings)

    assert processed == 2


@pytest.mark.asyncio
async def test_repeated_run_once_is_idempotent(fake_graph_client):
    account_id = await _create_account()
    media_id = await _create_media(instagram_account_id=account_id, media_url_refreshed_at=None)

    await media_url_refresh_worker.run_once(settings=get_settings())
    first = await _fetch(media_id)

    # Immediately due again is false now (just refreshed) — a second pass
    # right away must be a no-op, not a second Graph call for this item.
    await media_url_refresh_worker.run_once(settings=get_settings())
    second = await _fetch(media_id)

    assert first.media_url == second.media_url
    assert fake_graph_client.get_media_url_fields_calls.count(first.platform_media_id) == 1

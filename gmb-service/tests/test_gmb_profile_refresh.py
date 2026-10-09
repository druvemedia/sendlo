"""GMB-CONNECTION-1: automatic profile refresh in the review-sync worker.

Before this, `locations.get` ran only at enable-time, so an enabled location
nobody reopened reached its 30-day Content expiry and lost its Google
identifiers. The worker now re-runs the unchanged `_sync_profile` once the
last successful profile fetch is older than the refresh interval.

Real Postgres via `database.session_scope()` (same pattern as
`test_review_sync_worker.py`); Google faked; the Redis claim faked per test
(the shared `redis_client` singleton is bound to the first test's event loop)
except for one test that uses a fresh real `RedisClient`.
"""

import ast
import inspect
import textwrap
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete, update

from app.core.config import get_settings
from app.db.session import database
from app.models.enums import GmbProfileSyncStatus
from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.models.gmb_review import GmbReview
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.services.google_client import GooglePermissionDeniedError
from app.services.location_service import LocationService
from app.services.review_sync_service import ReviewSyncService
from app.workers import review_sync_worker
from app.workers.review_sync_worker import profile_refresh_due
from sendlo_shared.redis import RedisClient
from tests.fake_event_publisher import FakeEventPublisher
from tests.fake_google_client import FakeGoogleBusinessProfileClient

pytestmark = pytest.mark.asyncio

SETTINGS = get_settings()


class FakeClaims:
    """In-memory stand-in for `RedisClient.acquire_idempotency_lock` (SET NX)."""

    def __init__(self, *, raise_error: bool = False) -> None:
        self.keys: set[str] = set()
        self.calls = 0
        self.raise_error = raise_error

    async def acquire_idempotency_lock(self, key: str, *, ttl_seconds: int = 86400) -> bool:
        self.calls += 1
        if self.raise_error:
            raise ConnectionError("redis down")
        if key in self.keys:
            return False
        self.keys.add(key)
        return True


@pytest_asyncio.fixture(autouse=True)
async def _dispose_shared_engine_between_tests():
    yield
    await database.dispose()


@pytest_asyncio.fixture
async def fake_google(monkeypatch):
    fake = FakeGoogleBusinessProfileClient()
    monkeypatch.setattr(review_sync_worker, "google_client", fake)
    return fake


@pytest_asyncio.fixture(autouse=True)
async def fake_events(monkeypatch):
    fake = FakeEventPublisher()
    monkeypatch.setattr(review_sync_worker, "event_publisher", fake)
    return fake


@pytest_asyncio.fixture
async def claims(monkeypatch):
    fake = FakeClaims()
    monkeypatch.setattr(review_sync_worker, "redis_client", fake)
    return fake


def _bare(resource: str) -> str:
    return "locations/" + resource.rsplit("/", 1)[1]


async def _create_location(
    *,
    profile_age: timedelta | None,
    expires_in: timedelta = timedelta(days=20),
    enabled: bool = True,
    connected: bool = True,
) -> tuple[uuid.UUID, uuid.UUID, str]:
    resource = f"accounts/1/locations/{uuid.uuid4().hex[:10]}"
    now = datetime.now(timezone.utc)
    async with database.session_scope() as session:
        account_repo = GmbAccountRepository(session)
        location_repo = GmbLocationRepository(session)
        account = await account_repo.upsert_by_google_user_id(
            user_id=uuid.uuid4(),
            google_user_id=f"google-{uuid.uuid4().hex[:8]}",
            access_token="fake-token",
            refresh_token="fake-refresh",
            token_expires_at=None,
            scope=None,
            email=None,
        )
        if not connected:
            await account_repo.disconnect(account)
        location = await location_repo.upsert(
            gmb_account_id=account.id,
            google_account_resource="accounts/1",
            google_location_resource=resource,
            display_name="Old Name",
            address=None,
            is_verified=True,
            synced_at=now,
            content_expires_at=now + expires_in,
        )
        location.phone_number = "+1 000"
        location.website_uri = "https://old.example"
        if profile_age is not None:
            location.last_profile_synced_at = now - profile_age
            location.profile_sync_status = GmbProfileSyncStatus.OK
        if enabled:
            await location_repo.set_enabled(location, enabled=True)
        await session.flush()
        return location.id, account.id, resource


async def _load(location_id: uuid.UUID) -> GmbLocation:
    async with database.session_scope() as session:
        return await GmbLocationRepository(session).get_by_id(location_id)


async def _make_due_again(location_id: uuid.UUID) -> None:
    async with database.session_scope() as session:
        await session.execute(
            update(GmbLocation)
            .where(GmbLocation.id == location_id)
            .values(next_review_sync_at=datetime.now(timezone.utc) - timedelta(seconds=1))
        )


async def _cleanup(location_id: uuid.UUID, account_id: uuid.UUID) -> None:
    async with database.session_scope() as session:
        await session.execute(delete(GmbReview).where(GmbReview.gmb_location_id == location_id))
        await session.execute(delete(GmbLocation).where(GmbLocation.id == location_id))
        await session.execute(delete(GmbAccount).where(GmbAccount.id == account_id))


async def _run_for(location_id: uuid.UUID, settings=SETTINGS) -> None:
    """Drive exactly the per-location path `run_once` fans out to, so other
    rows left in the shared DB never affect these assertions."""
    await review_sync_worker._sync_one_location(location_id, settings=settings)


# ---------------------------------------------------------------------------
# profile_refresh_due (pure)
# ---------------------------------------------------------------------------
def _loc(*, last: timedelta | None, expires_in: timedelta | None = timedelta(days=20), resource: str | None = "accounts/1/locations/2"):
    now = datetime(2026, 10, 10, tzinfo=timezone.utc)
    return (
        GmbLocation(
            google_location_resource=resource,
            last_profile_synced_at=None if last is None else now - last,
            google_content_expires_at=None if expires_in is None else now + expires_in,
        ),
        now,
    )


async def test_due_when_profile_never_synced():
    location, now = _loc(last=None)
    assert profile_refresh_due(location, now=now, settings=SETTINGS) is True


async def test_not_due_when_profile_is_fresh():
    location, now = _loc(last=timedelta(days=SETTINGS.gmb_profile_refresh_interval_days) - timedelta(minutes=1))
    assert profile_refresh_due(location, now=now, settings=SETTINGS) is False


async def test_due_once_interval_has_elapsed():
    location, now = _loc(last=timedelta(days=SETTINGS.gmb_profile_refresh_interval_days))
    assert profile_refresh_due(location, now=now, settings=SETTINGS) is True


async def test_not_due_without_identifier():
    location, now = _loc(last=None, resource=None)
    assert profile_refresh_due(location, now=now, settings=SETTINGS) is False


async def test_not_due_inside_expiry_race_window():
    location, now = _loc(
        last=timedelta(days=29), expires_in=timedelta(seconds=SETTINGS.gmb_profile_refresh_min_remaining_seconds)
    )
    assert profile_refresh_due(location, now=now, settings=SETTINGS) is False


async def test_due_just_outside_expiry_race_window():
    location, now = _loc(
        last=timedelta(days=29),
        expires_in=timedelta(seconds=SETTINGS.gmb_profile_refresh_min_remaining_seconds + 60),
    )
    assert profile_refresh_due(location, now=now, settings=SETTINGS) is True


async def test_due_when_clock_missing_but_identifier_present():
    location, now = _loc(last=timedelta(days=10), expires_in=None)
    assert profile_refresh_due(location, now=now, settings=SETTINGS) is True


async def test_interval_must_stay_well_below_retention_window():
    with pytest.raises(ValueError):
        type(SETTINGS)(GMB_PROFILE_REFRESH_INTERVAL_DAYS=21)


# ---------------------------------------------------------------------------
# Worker integration
# ---------------------------------------------------------------------------
async def test_stale_profile_is_refreshed_and_review_sync_still_runs(fake_google, claims):
    location_id, account_id, resource = await _create_location(profile_age=timedelta(days=8))
    fake_google.profile_by_resource[_bare(resource)] = {
        "title": "Fresh Name",
        "phoneNumbers": {"primaryPhone": "+1 555 0100"},
        "websiteUri": "https://fresh.example",
    }
    try:
        before = datetime.now(timezone.utc)
        await _run_for(location_id)

        assert fake_google.get_location_call_log == [_bare(resource)]
        assert fake_google.list_reviews_calls == 1
        location = await _load(location_id)
        assert location.display_name == "Fresh Name"
        assert location.phone_number == "+1 555 0100"
        assert location.website_uri == "https://fresh.example"
        assert location.profile_sync_status == GmbProfileSyncStatus.OK
        assert location.last_profile_synced_at >= before
        expected = timedelta(days=SETTINGS.gmb_profile_content_retention_days)
        assert abs((location.google_content_expires_at - location.last_profile_synced_at) - expected) < timedelta(seconds=1)
        # The refresh never touches the identifiers.
        assert location.google_location_resource == resource
        assert location.google_account_resource == "accounts/1"
    finally:
        await _cleanup(location_id, account_id)


async def test_never_synced_profile_is_refreshed(fake_google, claims):
    location_id, account_id, resource = await _create_location(profile_age=None)
    try:
        await _run_for(location_id)
        assert fake_google.get_location_calls == 1
        assert (await _load(location_id)).profile_sync_status == GmbProfileSyncStatus.OK
    finally:
        await _cleanup(location_id, account_id)


async def test_fresh_profile_is_not_refreshed(fake_google, claims):
    location_id, account_id, _ = await _create_location(profile_age=timedelta(days=1))
    try:
        await _run_for(location_id)
        assert fake_google.get_location_calls == 0
        assert claims.calls == 0
        assert fake_google.list_reviews_calls == 1
    finally:
        await _cleanup(location_id, account_id)


async def test_refresh_rescues_location_close_to_expiry(fake_google, claims):
    """The functional cliff: 25-day-old profile, 5 days of Content left."""
    location_id, account_id, resource = await _create_location(
        profile_age=timedelta(days=25), expires_in=timedelta(days=5)
    )
    try:
        await _run_for(location_id)
        location = await _load(location_id)
        assert location.google_content_expires_at > datetime.now(timezone.utc) + timedelta(days=29)
        assert location.google_location_resource == resource
        assert location.profile_sync_status == GmbProfileSyncStatus.OK
    finally:
        await _cleanup(location_id, account_id)


async def test_failed_refresh_keeps_last_good_data_and_clock(fake_google, claims):
    location_id, account_id, resource = await _create_location(profile_age=timedelta(days=8))
    fake_google.get_location_queue[_bare(resource)] = [GooglePermissionDeniedError("403")]
    before = await _load(location_id)
    try:
        await _run_for(location_id)

        location = await _load(location_id)
        assert location.profile_sync_status == GmbProfileSyncStatus.FAILED
        assert location.profile_sync_error
        assert location.google_content_expires_at == before.google_content_expires_at
        assert location.last_profile_synced_at == before.last_profile_synced_at
        assert location.phone_number == "+1 000"
        assert location.google_location_resource == resource
        assert fake_google.list_reviews_calls == 1  # review sync unaffected
    finally:
        await _cleanup(location_id, account_id)


async def test_failed_refresh_is_throttled_until_claim_expires(fake_google, claims):
    location_id, account_id, resource = await _create_location(profile_age=timedelta(days=8))
    fake_google.get_location_queue[_bare(resource)] = [
        GooglePermissionDeniedError("403"),
        GooglePermissionDeniedError("403"),
    ]
    try:
        await _run_for(location_id)
        await _make_due_again(location_id)
        await _run_for(location_id)

        assert fake_google.get_location_calls == 1
        assert fake_google.list_reviews_calls == 2

        claims.keys.clear()  # backoff window elapsed
        await _make_due_again(location_id)
        await _run_for(location_id)
        assert fake_google.get_location_calls == 2
    finally:
        await _cleanup(location_id, account_id)


async def test_claim_fails_open_when_redis_is_unavailable(fake_google, monkeypatch):
    monkeypatch.setattr(review_sync_worker, "redis_client", FakeClaims(raise_error=True))
    location_id, account_id, _ = await _create_location(profile_age=timedelta(days=8))
    try:
        await _run_for(location_id)
        assert fake_google.get_location_calls == 1
        assert (await _load(location_id)).profile_sync_status == GmbProfileSyncStatus.OK
    finally:
        await _cleanup(location_id, account_id)


async def test_claim_uses_real_redis_set_nx(fake_google, monkeypatch):
    client = RedisClient(SETTINGS.redis_url)
    monkeypatch.setattr(review_sync_worker, "redis_client", client)
    location_id, account_id, resource = await _create_location(profile_age=timedelta(days=8))
    fake_google.get_location_queue[_bare(resource)] = [GooglePermissionDeniedError("403")]
    key = f"idempotency:gmb-profile-refresh:{location_id}"
    try:
        await _run_for(location_id)
        await _make_due_again(location_id)
        await _run_for(location_id)

        assert fake_google.get_location_calls == 1
        ttl = await client.client.ttl(key)
        assert 0 < ttl <= SETTINGS.gmb_profile_refresh_failure_backoff_seconds
    finally:
        await client.client.delete(key)
        await client.close()
        await _cleanup(location_id, account_id)


async def test_no_refresh_inside_expiry_race_window(fake_google, claims):
    location_id, account_id, _ = await _create_location(
        profile_age=timedelta(days=29), expires_in=timedelta(minutes=30)
    )
    try:
        await _run_for(location_id)
        assert fake_google.get_location_calls == 0
        assert fake_google.list_reviews_calls == 1
    finally:
        await _cleanup(location_id, account_id)


@pytest.mark.parametrize("enabled,connected", [(False, True), (True, False)])
async def test_no_refresh_for_disabled_or_disconnected(fake_google, claims, enabled, connected):
    location_id, account_id, _ = await _create_location(
        profile_age=timedelta(days=8), enabled=enabled, connected=connected
    )
    try:
        await _run_for(location_id)
        assert fake_google.get_location_calls == 0
        assert claims.calls == 0
    finally:
        await _cleanup(location_id, account_id)


async def test_no_refresh_after_content_expired(fake_google, claims):
    location_id, account_id, _ = await _create_location(
        profile_age=timedelta(days=31), expires_in=timedelta(seconds=-1)
    )
    try:
        await _run_for(location_id)
        assert fake_google.get_location_calls == 0
        assert fake_google.list_reviews_calls == 0
        assert (await _load(location_id)).profile_sync_status == GmbProfileSyncStatus.EXPIRED
    finally:
        await _cleanup(location_id, account_id)


async def test_kill_switch_disables_refresh(fake_google, claims):
    settings = SETTINGS.model_copy(update={"gmb_profile_refresh_enabled": False})
    location_id, account_id, _ = await _create_location(profile_age=timedelta(days=8))
    try:
        await _run_for(location_id, settings=settings)
        assert fake_google.get_location_calls == 0
        assert fake_google.list_reviews_calls == 1
    finally:
        await _cleanup(location_id, account_id)


async def test_refresh_survives_a_review_sync_crash(fake_google, claims, monkeypatch):
    async def _boom(self, *, location, account):
        raise RuntimeError("unexpected review-sync bug")

    monkeypatch.setattr(ReviewSyncService, "sync_location", _boom)
    location_id, account_id, resource = await _create_location(profile_age=timedelta(days=8))
    fake_google.profile_by_resource[_bare(resource)] = {"title": "Fresh Name"}
    try:
        with pytest.raises(RuntimeError):
            await _run_for(location_id)
        location = await _load(location_id)
        assert location.display_name == "Fresh Name"
        assert location.profile_sync_status == GmbProfileSyncStatus.OK
    finally:
        await _cleanup(location_id, account_id)


async def test_run_once_refreshes_due_location(fake_google, claims):
    location_id, account_id, resource = await _create_location(profile_age=timedelta(days=8))
    try:
        await review_sync_worker.run_once(settings=SETTINGS)
        assert _bare(resource) in fake_google.get_location_call_log
        assert (await _load(location_id)).profile_sync_status == GmbProfileSyncStatus.OK
    finally:
        await _cleanup(location_id, account_id)


async def test_location_kept_enabled_for_sixty_days_never_expires(fake_google, claims):
    """Simulated weekly worker visits over 60 days: the Content clock is
    always re-armed before it can run out."""
    location_id, account_id, resource = await _create_location(profile_age=timedelta(days=0))
    try:
        for _ in range(9):  # ~63 days in 7-day steps
            async with database.session_scope() as session:
                # Age every stored timestamp by 7 days instead of moving the clock.
                await session.execute(
                    update(GmbLocation)
                    .where(GmbLocation.id == location_id)
                    .values(
                        last_profile_synced_at=GmbLocation.last_profile_synced_at - timedelta(days=7),
                        google_content_expires_at=GmbLocation.google_content_expires_at - timedelta(days=7),
                        next_review_sync_at=datetime.now(timezone.utc) - timedelta(seconds=1),
                    )
                )
            claims.keys.clear()
            await _run_for(location_id)
            location = await _load(location_id)
            assert location.google_location_resource == resource
            assert location.profile_sync_status != GmbProfileSyncStatus.EXPIRED
            assert location.google_content_expires_at > datetime.now(timezone.utc)
        assert fake_google.get_location_calls >= 8
    finally:
        await _cleanup(location_id, account_id)


# ---------------------------------------------------------------------------
# Boundaries
# ---------------------------------------------------------------------------
_WRITE_METHODS = {"create_local_post", "patch_local_post", "delete_local_post", "update_review_reply"}


def _called_attributes(obj) -> set[str]:
    tree = ast.parse(textwrap.dedent(inspect.getsource(obj)))
    return {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }


async def test_refresh_profile_only_delegates_to_sync_profile():
    assert _called_attributes(LocationService.refresh_profile) == {"_sync_profile"}


async def test_worker_never_calls_google_write_methods():
    assert not (_called_attributes(review_sync_worker) & _WRITE_METHODS)

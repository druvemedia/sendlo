"""GMB-RETENTION-1: the shared Content clock runs from the EARLIEST fetch of
the Content a location row still holds, and the review-sync worker re-runs
discovery weekly so an active location stays fresh.

Before this, a discovery pass (which re-fetches only name/address/
verification/identifiers) re-armed the 30-day clock for profile-only Content
fetched weeks earlier, and a profile sync re-armed it for the account
identifier it never re-fetches.

Repository rules use the rolled-back `db_session`; the worker tests use real
Postgres through `database.session_scope()` with Google and Redis faked, like
`test_gmb_profile_refresh.py`.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, update

from app.models.enums import GmbProfileSyncStatus
from app.models.gmb_location import GmbLocation
from app.models.gmb_review import GmbReview
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.db.session import database
from app.workers.review_sync_worker import discovery_refresh_due
from tests.test_gmb_profile_refresh import (  # noqa: F401 - fixtures are used by name
    SETTINGS,
    _cleanup,
    _create_location,
    _dispose_shared_engine_between_tests,
    _load,
    _run_for,
    claims,
    fake_events,
    fake_google,
)

pytestmark = pytest.mark.asyncio

R = timedelta(days=30)
PROFILE = dict(
    display_name="Name", address="1 Main St", phone_number="+1 555", website_uri="https://x.example",
    primary_category_name="Salon", regular_hours={"periods": []}, business_status="OPEN", place_id="ChIJ1",
    service_items=None,
)


async def _account(session):
    return await GmbAccountRepository(session).upsert_by_google_user_id(
        user_id=uuid.uuid4(), google_user_id=f"g-{uuid.uuid4().hex[:8]}", access_token="t", refresh_token="r",
        token_expires_at=None, scope=None, email=None,
    )


async def _discover(repo, account, resource, at):
    return await repo.upsert(
        gmb_account_id=account.id, google_account_resource="accounts/1", google_location_resource=resource,
        display_name="Name", address="1 Main St", is_verified=True, synced_at=at, content_expires_at=at + R,
    )


async def _profile(repo, location, at):
    await repo.save_profile_sync_success(location, **PROFILE, synced_at=at, content_expires_at=at + R)


def _res():
    return f"accounts/1/locations/{uuid.uuid4().hex[:10]}"


# ------------------------------------------------------------------ repository
async def test_discovery_never_extends_older_profile_content(db_session):
    now = datetime.now(timezone.utc)
    repo = GmbLocationRepository(db_session)
    account, res = await _account(db_session), _res()
    location = await _discover(repo, account, res, now - timedelta(days=20))
    await _profile(repo, location, now - timedelta(days=20))
    await _discover(repo, account, res, now)  # partial refresh: discovery group only
    assert location.last_synced_at == now
    assert location.google_content_expires_at == now - timedelta(days=20) + R  # still the profile fetch's clock
    assert location.phone_number == "+1 555"


async def test_profile_sync_never_extends_older_discovery_content(db_session):
    now = datetime.now(timezone.utc)
    repo = GmbLocationRepository(db_session)
    location = await _discover(repo, await _account(db_session), _res(), now - timedelta(days=20))
    await _profile(repo, location, now)  # partial refresh: account id / is_verified not re-fetched
    assert location.google_content_expires_at == now - timedelta(days=20) + R


async def test_both_fresh_means_a_full_window(db_session):
    now = datetime.now(timezone.utc)
    repo = GmbLocationRepository(db_session)
    account, res = await _account(db_session), _res()
    location = await _discover(repo, account, res, now - timedelta(days=20))
    await _profile(repo, location, now - timedelta(minutes=5))
    await _discover(repo, account, res, now)
    assert location.google_content_expires_at == now - timedelta(minutes=5) + R


async def test_new_location_without_profile_gets_a_discovery_window(db_session):
    now = datetime.now(timezone.utc)
    location = await _discover(GmbLocationRepository(db_session), await _account(db_session), _res(), now)
    assert location.google_content_expires_at == now + R


async def test_profile_content_past_retention_is_cleared_not_revived_by_discovery(db_session):
    now = datetime.now(timezone.utc)
    repo = GmbLocationRepository(db_session)
    account, res = await _account(db_session), _res()
    location = await _discover(repo, account, res, now - timedelta(days=31))
    await _profile(repo, location, now - timedelta(days=31))
    # Not swept yet; a discovery arrives first.
    await _discover(repo, account, res, now)
    for field in GmbLocationRepository._PROFILE_ONLY_FIELDS:
        assert getattr(location, field) is None, field
    assert location.profile_sync_status == GmbProfileSyncStatus.PENDING
    assert location.display_name == "Name" and location.google_location_resource == res  # freshly re-fetched
    assert location.google_content_expires_at == now + R


async def test_expiry_boundary_is_exact(db_session):
    now = datetime.now(timezone.utc)
    repo = GmbLocationRepository(db_session)
    location = await _discover(repo, await _account(db_session), _res(), now - timedelta(days=20))
    await _profile(repo, location, now)
    expires = location.google_content_expires_at  # = discovery + 30d
    assert await repo._apply_content_expiry(location, now=expires - timedelta(seconds=1)) is False
    assert location.phone_number == "+1 555"
    assert await repo._apply_content_expiry(location, now=expires) is True
    assert location.phone_number is None and location.google_location_resource is None
    assert location.profile_sync_status == GmbProfileSyncStatus.EXPIRED


async def test_sweep_clears_on_the_corrected_clock(db_session):
    now = datetime.now(timezone.utc)
    repo = GmbLocationRepository(db_session)
    location = await _discover(repo, await _account(db_session), _res(), now - timedelta(days=25))
    await _profile(repo, location, now - timedelta(days=10))
    # Old clock: profile + 30 = 20 days away. Corrected: discovery + 30 = 5 days away.
    assert location.google_content_expires_at == now - timedelta(days=25) + R
    await db_session.flush()
    assert await repo.clear_expired_content(now=now + timedelta(days=4)) == 0
    assert location.phone_number == "+1 555"
    assert await repo.clear_expired_content(now=now + timedelta(days=6)) >= 1
    await db_session.refresh(location)
    assert location.google_location_resource is None and location.phone_number is None


async def test_failed_profile_sync_still_never_moves_the_clock(db_session):
    now = datetime.now(timezone.utc)
    repo = GmbLocationRepository(db_session)
    location = await _discover(repo, await _account(db_session), _res(), now - timedelta(days=5))
    await _profile(repo, location, now - timedelta(days=5))
    before = location.google_content_expires_at
    await repo.save_profile_sync_failure(location, error="boom", attempted_at=now)
    assert location.google_content_expires_at == before


# ------------------------------------------------------------- due (pure)
def _due_loc(*, discovered_ago, expires_in=timedelta(days=20), resource="accounts/1/locations/2"):
    now = datetime(2026, 10, 10, tzinfo=timezone.utc)
    loc = GmbLocation(google_location_resource=resource,
                      last_synced_at=None if discovered_ago is None else now - discovered_ago,
                      google_content_expires_at=None if expires_in is None else now + expires_in)
    return loc, now


@pytest.mark.parametrize("kwargs,due", [
    (dict(discovered_ago=timedelta(days=7)), True),
    (dict(discovered_ago=timedelta(days=6, hours=23)), False),
    (dict(discovered_ago=None), True),
    (dict(discovered_ago=timedelta(days=9), resource=None), False),
    (dict(discovered_ago=timedelta(days=9), expires_in=timedelta(minutes=30)), False),
])
async def test_discovery_refresh_due(kwargs, due):
    loc, now = _due_loc(**kwargs)
    assert discovery_refresh_due(loc, now=now, settings=SETTINGS) is due


# ------------------------------------------------------------------ worker
def _serve_discovery(fake, resources):
    fake.business_accounts = [{"name": "accounts/1"}]
    fake.locations_by_account = {"accounts/1": [
        {"name": "locations/" + r.rsplit("/", 1)[1], "title": "Name", "metadata": {"hasVoiceOfMerchant": True}}
        for r in resources
    ]}
    calls = {"accounts": 0}
    original = fake.list_business_accounts

    async def counted(**kw):
        calls["accounts"] += 1
        return await original(**kw)

    fake.list_business_accounts = counted
    return calls


async def _age(location_id, *, discovery=None, profile=None, expires=None):
    values = {"next_review_sync_at": datetime.now(timezone.utc) - timedelta(seconds=1)}
    if discovery is not None:
        values["last_synced_at"] = datetime.now(timezone.utc) - discovery
    if profile is not None:
        values["last_profile_synced_at"] = datetime.now(timezone.utc) - profile
    if expires is not None:
        values["google_content_expires_at"] = datetime.now(timezone.utc) + expires
    async with database.session_scope() as session:
        await session.execute(update(GmbLocation).where(GmbLocation.id == location_id).values(**values))


async def test_stale_discovery_is_re_run_and_review_sync_continues(fake_google, claims):
    location_id, account_id, resource = await _create_location(profile_age=timedelta(days=1))
    try:
        calls = _serve_discovery(fake_google, [resource])
        await _age(location_id, discovery=timedelta(days=8), profile=timedelta(days=1), expires=timedelta(days=22))
        await _run_for(location_id)
        location = await _load(location_id)
        assert calls["accounts"] == 1
        assert datetime.now(timezone.utc) - location.last_synced_at < timedelta(minutes=1)
        # Profile (1 day old) is now the earliest fetch.
        assert abs(location.google_content_expires_at - (location.last_profile_synced_at + R)) < timedelta(seconds=1)
        assert fake_google.list_reviews_calls >= 1
    finally:
        await _cleanup(location_id, account_id)


async def test_fresh_discovery_is_not_re_run(fake_google, claims):
    location_id, account_id, resource = await _create_location(profile_age=timedelta(days=1))
    try:
        calls = _serve_discovery(fake_google, [resource])
        await _age(location_id, discovery=timedelta(days=2))
        await _run_for(location_id)
        assert calls["accounts"] == 0
    finally:
        await _cleanup(location_id, account_id)


async def test_one_re_discovery_per_account_per_window(fake_google, claims):
    a_id, account_id, a_res = await _create_location(profile_age=timedelta(days=1))
    b_res = "accounts/1/locations/" + uuid.uuid4().hex[:10]
    async with database.session_scope() as session:
        repo = GmbLocationRepository(session)
        now = datetime.now(timezone.utc)
        b = await repo.upsert(gmb_account_id=account_id, google_account_resource="accounts/1", google_location_resource=b_res,
                              display_name="B", address=None, is_verified=True, synced_at=now, content_expires_at=now + R)
        await repo.set_enabled(b, enabled=True)
        b_id = b.id
    try:
        calls = _serve_discovery(fake_google, [a_res, b_res])
        await _age(a_id, discovery=timedelta(days=8))
        await _age(b_id, discovery=timedelta(days=8))
        await _run_for(a_id)
        await _run_for(b_id)
        assert calls["accounts"] == 1  # the account claim dedupes the second location
        assert datetime.now(timezone.utc) - (await _load(b_id)).last_synced_at < timedelta(minutes=1)
    finally:
        async with database.session_scope() as session:
            await session.execute(delete(GmbReview).where(GmbReview.gmb_location_id == b_id))
            await session.execute(delete(GmbLocation).where(GmbLocation.id == b_id))
        await _cleanup(a_id, account_id)


async def test_failed_re_discovery_never_blocks_review_sync_or_moves_the_clock(fake_google, claims):
    location_id, account_id, resource = await _create_location(profile_age=timedelta(days=1))
    try:
        async def boom(**kw):
            raise RuntimeError("google down")

        fake_google.list_business_accounts = boom
        await _age(location_id, discovery=timedelta(days=8), expires=timedelta(days=22))
        before = (await _load(location_id)).google_content_expires_at
        await _run_for(location_id)
        location = await _load(location_id)
        assert location.google_content_expires_at == before
        assert location.google_location_resource == resource
        assert fake_google.list_reviews_calls >= 1
    finally:
        await _cleanup(location_id, account_id)


async def test_active_location_with_both_clocks_aging_never_expires(fake_google, claims):
    """Weekly visits over ~63 days, ageing BOTH fetch timestamps and the clock
    by 7 days each step: discovery + profile refresh keep re-arming it."""
    location_id, account_id, resource = await _create_location(profile_age=timedelta(days=0))
    try:
        _serve_discovery(fake_google, [resource])
        for _ in range(9):
            async with database.session_scope() as session:
                await session.execute(
                    update(GmbLocation).where(GmbLocation.id == location_id).values(
                        last_synced_at=GmbLocation.last_synced_at - timedelta(days=7),
                        last_profile_synced_at=GmbLocation.last_profile_synced_at - timedelta(days=7),
                        google_content_expires_at=GmbLocation.google_content_expires_at - timedelta(days=7),
                        next_review_sync_at=datetime.now(timezone.utc) - timedelta(seconds=1),
                    )
                )
            claims.keys.clear()
            await _run_for(location_id)
            location = await _load(location_id)
            assert location.google_location_resource == resource
            assert location.google_content_expires_at > datetime.now(timezone.utc) + timedelta(days=20)
    finally:
        await _cleanup(location_id, account_id)


async def test_without_re_discovery_a_location_expires_on_its_discovery_clock(fake_google, claims):
    """Documents why the weekly re-discovery exists: profile refreshes alone
    cannot keep the account identifier past discovery + 30 days."""
    location_id, account_id, resource = await _create_location(profile_age=timedelta(days=8))
    try:
        await _age(location_id, discovery=timedelta(days=29, hours=23))
        async with database.session_scope() as session:
            repo = GmbLocationRepository(session)
            location = await repo.get_by_id(location_id)
            await repo.save_profile_sync_success(location, **PROFILE, synced_at=datetime.now(timezone.utc),
                                                 content_expires_at=datetime.now(timezone.utc) + R)
            assert location.google_content_expires_at - datetime.now(timezone.utc) < timedelta(hours=1)
    finally:
        await _cleanup(location_id, account_id)

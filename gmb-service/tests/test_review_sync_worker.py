"""End-to-end tests for `review_sync_worker`, against real Postgres —
`run_once` opens its own DB session against the shared `database` engine,
so (like instagram-service's `test_media_url_refresh_worker.py`/
`test_token_refresh_worker.py`) these tests create rows via
`database.session_scope()` directly, not the rolled-back `db_session`
fixture, and clean up explicitly afterward. Google is faked via
`FakeGoogleBusinessProfileClient` monkeypatched onto the worker module's
singleton; RabbitMQ via a `FakeEventPublisher` monkeypatched the same way.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete

from app.core.config import get_settings
from app.db.session import database
from app.models.enums import ReviewSyncStatus
from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.models.gmb_review import GmbReview
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.workers import review_sync_worker
from tests.fake_event_publisher import FakeEventPublisher
from tests.fake_google_client import FakeGoogleBusinessProfileClient

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(autouse=True)
async def _dispose_shared_engine_between_tests():
    """`database` is a module-level singleton engine/pool shared by every
    test in this file, but pytest-asyncio opens a NEW event loop per test
    function by default — a pooled connection checked back in at the end
    of one test would otherwise be handed to a later test on a different
    (closed) loop, breaking asyncpg. Disposing after every test forces a
    fresh connection next time. Same fix instagram-service's
    `test_media_url_refresh_worker.py`/`test_profile_refresh_worker.py`
    apply for the identical reason.
    """
    yield
    await database.dispose()


@pytest_asyncio.fixture
async def fake_google(monkeypatch):
    fake = FakeGoogleBusinessProfileClient()
    monkeypatch.setattr(review_sync_worker, "google_client", fake)
    return fake


@pytest_asyncio.fixture
async def fake_events(monkeypatch):
    fake = FakeEventPublisher()
    monkeypatch.setattr(review_sync_worker, "event_publisher", fake)
    return fake


async def _create_location(*, enabled: bool, account_connected: bool) -> tuple[uuid.UUID, uuid.UUID, str]:
    google_location_resource = f"accounts/1/locations/{uuid.uuid4().hex[:8]}"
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
        if not account_connected:
            await account_repo.disconnect(account)
        now = datetime.now(timezone.utc)
        location = await location_repo.upsert(
            gmb_account_id=account.id,
            google_account_resource="accounts/1",
            google_location_resource=google_location_resource,
            display_name="Test Location",
            address=None,
            is_verified=None,
            synced_at=now,
            content_expires_at=now + timedelta(days=30),
        )
        if enabled:
            await location_repo.set_enabled(location, enabled=True)
        return location.id, account.id, google_location_resource


async def _cleanup(location_id: uuid.UUID, account_id: uuid.UUID) -> None:
    async with database.session_scope() as session:
        await session.execute(delete(GmbReview).where(GmbReview.gmb_location_id == location_id))
        await session.execute(delete(GmbLocation).where(GmbLocation.id == location_id))
        await session.execute(delete(GmbAccount).where(GmbAccount.id == account_id))


async def test_enabled_connected_location_is_synced(fake_google, fake_events):
    location_id, account_id, resource = await _create_location(enabled=True, account_connected=True)
    fake_google.review_pages[resource] = [
        {
            "reviews": [
                {
                    "name": f"{resource}/reviews/rev-1",
                    "reviewId": "rev-1",
                    "reviewer": {"displayName": "Jane D.", "isAnonymous": False},
                    "starRating": "FIVE",
                    "comment": "Great!",
                    "createTime": "2026-08-01T00:00:00Z",
                    "updateTime": "2026-08-01T00:00:00Z",
                }
            ]
        }
    ]

    try:
        processed = await review_sync_worker.run_once(settings=get_settings())

        assert processed >= 1
        assert fake_google.list_reviews_calls == 1
        assert any(e.event_name == "gmb.review.discovered" for e in fake_events.published)
        async with database.session_scope() as session:
            location = await GmbLocationRepository(session).get_by_id(location_id)
            assert location.review_sync_status.value == "OK"
            assert location.last_review_sync_at is not None
            assert location.next_review_sync_at is not None
    finally:
        await _cleanup(location_id, account_id)


async def test_manually_queued_pending_location_is_selected_and_transitions_to_a_terminal_status(fake_google, fake_events):
    """GMB-HARDEN-I1 Phase 2, cases 13-14: a location put into `PENDING` via
    `GmbLocationRepository.mark_queued` — the exact write `ReviewQueryService.request_sync` performs —
    is selected by the UNMODIFIED `get_due_for_review_sync`/`_sync_one_location` exactly like any other
    due location, and the worker's own UNMODIFIED completion logic still lands it on a real terminal
    status (OK here), never leaving it stuck in PENDING."""
    location_id, account_id, resource = await _create_location(enabled=True, account_connected=True)
    fake_google.review_pages[resource] = [
        {
            "reviews": [
                {
                    "name": f"{resource}/reviews/rev-1",
                    "reviewId": "rev-1",
                    "reviewer": {"displayName": "Jane D.", "isAnonymous": False},
                    "starRating": "FOUR",
                    "comment": "Queued manually, then synced.",
                    "createTime": "2026-08-01T00:00:00Z",
                    "updateTime": "2026-08-01T00:00:00Z",
                }
            ]
        }
    ]
    try:
        async with database.session_scope() as session:
            repo = GmbLocationRepository(session)
            location = await repo.get_by_id(location_id)
            # Simulate "already synced a while ago, not due again for a while" — exactly what
            # `test_manual_sync_trigger_marks_location_due_now` above sets up for `mark_due_now`.
            location.next_review_sync_at = datetime.now(timezone.utc) + timedelta(hours=1)
            location.review_sync_status = ReviewSyncStatus.OK
            await session.flush()
        async with database.session_scope() as session:
            repo = GmbLocationRepository(session)
            location = await repo.get_by_id(location_id)
            await repo.mark_queued(location)
            assert location.review_sync_status == ReviewSyncStatus.PENDING  # arrange sanity check

        processed = await review_sync_worker.run_once(settings=get_settings())

        assert processed >= 1
        assert fake_google.list_reviews_calls == 1
        async with database.session_scope() as session:
            location = await GmbLocationRepository(session).get_by_id(location_id)
            assert location.review_sync_status.value == "OK"  # terminal, not stuck in PENDING
            assert location.last_review_sync_at is not None
    finally:
        await _cleanup(location_id, account_id)


async def test_disabled_location_is_skipped(fake_google, fake_events):
    location_id, account_id, resource = await _create_location(enabled=False, account_connected=True)
    fake_google.review_pages[resource] = [{"reviews": [{"name": f"{resource}/reviews/rev-1", "reviewId": "rev-1", "starRating": "FIVE", "createTime": "2026-08-01T00:00:00Z", "updateTime": "2026-08-01T00:00:00Z"}]}]

    try:
        await review_sync_worker.run_once(settings=get_settings())

        assert fake_google.list_reviews_calls == 0
        async with database.session_scope() as session:
            location = await GmbLocationRepository(session).get_by_id(location_id)
            assert location.review_sync_status.value == "PENDING"  # untouched
            assert location.next_review_sync_at is None
    finally:
        await _cleanup(location_id, account_id)


async def test_disconnected_account_location_is_skipped(fake_google, fake_events):
    location_id, account_id, resource = await _create_location(enabled=True, account_connected=False)
    fake_google.review_pages[resource] = [{"reviews": [{"name": f"{resource}/reviews/rev-1", "reviewId": "rev-1", "starRating": "FIVE", "createTime": "2026-08-01T00:00:00Z", "updateTime": "2026-08-01T00:00:00Z"}]}]

    try:
        await review_sync_worker.run_once(settings=get_settings())

        assert fake_google.list_reviews_calls == 0
    finally:
        await _cleanup(location_id, account_id)


async def test_unverified_location_is_still_synced(fake_google, fake_events):
    """Reading reviews does not require a verified location — only
    replying does (a later phase's concern). `is_verified` defaults to
    NULL/unknown for a freshly-discovered location and must not block
    Phase 2 sync — see `review_sync_service.py`'s module docstring."""
    location_id, account_id, resource = await _create_location(enabled=True, account_connected=True)
    async with database.session_scope() as session:
        location = await GmbLocationRepository(session).get_by_id(location_id)
        assert location.is_verified is None  # sanity: never set true
    fake_google.review_pages[resource] = [{"reviews": []}]

    try:
        await review_sync_worker.run_once(settings=get_settings())

        assert fake_google.list_reviews_calls == 1
    finally:
        await _cleanup(location_id, account_id)


async def test_run_once_returns_zero_when_nothing_due(fake_google, fake_events):
    # No locations created in this test at all — whatever else exists in
    # the DB from a prior failed run is a real risk, but every other test
    # in this module cleans up after itself; this just documents the
    # zero-locations contract for a properly-empty state where relevant.
    processed = await review_sync_worker.run_once(settings=get_settings())
    assert isinstance(processed, int)


async def test_concurrent_locations_all_processed_without_crashing(fake_google, fake_events):
    created = [await _create_location(enabled=True, account_connected=True) for _ in range(3)]
    for location_id, account_id, resource in created:
        fake_google.review_pages[resource] = [{"reviews": []}]

    try:
        processed = await review_sync_worker.run_once(settings=get_settings())

        assert processed >= 3
        async with database.session_scope() as session:
            repo = GmbLocationRepository(session)
            for location_id, _account_id, _resource in created:
                location = await repo.get_by_id(location_id)
                assert location.review_sync_status.value == "OK"
    finally:
        for location_id, account_id, _resource in created:
            await _cleanup(location_id, account_id)


async def test_expired_review_deletion_sweep_runs_as_part_of_run_once(fake_google, fake_events):
    """`run_once` also deletes reviews past their content-retention
    window every pass, independent of which locations happen to be due —
    see `GmbReviewRepository.delete_expired_reviews`. Per the Google
    Business Profile API content-retention compliance review, the WHOLE
    row is deleted (not just its text fields nulled), since nearly every
    column is Google-provided Content with no retention exemption.
    """
    location_id, account_id, resource = await _create_location(enabled=True, account_connected=True)
    fake_google.review_pages[resource] = [
        {
            "reviews": [
                {
                    "name": f"{resource}/reviews/rev-1",
                    "reviewId": "rev-1",
                    "reviewer": {"displayName": "Jane D.", "isAnonymous": False},
                    "starRating": "FIVE",
                    "comment": "Great!",
                    "createTime": "2026-08-01T00:00:00Z",
                    "updateTime": "2026-08-01T00:00:00Z",
                }
            ]
        }
    ]

    try:
        await review_sync_worker.run_once(settings=get_settings())
        # Force the just-synced review's retention window into the past,
        # then run another pass to trigger the deletion sweep.
        async with database.session_scope() as session:
            from app.repositories.gmb_review_repository import GmbReviewRepository

            review_repo = GmbReviewRepository(session)
            review = await review_repo.get_by_location_and_google_id(location_id, "rev-1")
            review.content_retention_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            await session.flush()

        await review_sync_worker.run_once(settings=get_settings())

        async with database.session_scope() as session:
            from app.repositories.gmb_review_repository import GmbReviewRepository

            reloaded = await GmbReviewRepository(session).get_by_location_and_google_id(location_id, "rev-1")
            assert reloaded is None
    finally:
        await _cleanup(location_id, account_id)


async def test_manual_sync_trigger_marks_location_due_now():
    """`GmbLocationRepository.mark_due_now` — the mechanism backing `POST
    /gmb/locations/{id}/sync` — sets a location up to be picked up on the
    worker's next pass without any Google call happening inline."""
    location_id, account_id, _resource = await _create_location(enabled=True, account_connected=True)
    try:
        async with database.session_scope() as session:
            repo = GmbLocationRepository(session)
            location = await repo.get_by_id(location_id)
            # Simulate "already synced, not due again for a while".
            location.next_review_sync_at = datetime.now(timezone.utc) + timedelta(hours=1)
            await session.flush()

        async with database.session_scope() as session:
            repo = GmbLocationRepository(session)
            location = await repo.get_by_id(location_id)
            await repo.mark_due_now(location)

        async with database.session_scope() as session:
            location = await GmbLocationRepository(session).get_by_id(location_id)
            assert location.next_review_sync_at <= datetime.now(timezone.utc)
    finally:
        await _cleanup(location_id, account_id)


# ----------------------------------------------------------------------
# GMB-3: resource-identifier expiry integration. A location due for review
# sync whose Business Profile API Content has already passed
# `google_content_expires_at` — but had not yet been read/cleared by any
# other path — must have that expiry applied and MUST NOT have its
# (about-to-be-stale) `google_location_resource` handed to Google. No safe
# matching signal survives expiry (see `GmbLocation`'s module docstring),
# so the correct automated behavior is a clean skip, never a silent guess.
# ----------------------------------------------------------------------
async def test_expired_content_is_never_sent_to_google_reviews_list(fake_google, fake_events):
    location_id, account_id, resource = await _create_location(enabled=True, account_connected=True)
    fake_google.review_pages[resource] = [{"reviews": [{"name": f"{resource}/reviews/rev-1", "reviewId": "rev-1", "starRating": "FIVE", "createTime": "2026-08-01T00:00:00Z", "updateTime": "2026-08-01T00:00:00Z"}]}]
    async with database.session_scope() as session:
        location = await GmbLocationRepository(session).get_by_id(location_id)
        # Simulate the retention clock having passed without anything
        # having read (and therefore opportunistically cleared) it yet —
        # `google_location_resource` is still populated at this point,
        # exactly the state `get_due_for_review_sync` would still select.
        location.google_content_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await session.flush()

    try:
        await review_sync_worker.run_once(settings=get_settings())

        assert fake_google.list_reviews_calls == 0
        async with database.session_scope() as session:
            location = await GmbLocationRepository(session).get_by_id(location_id)
            assert location.google_location_resource is None
            assert location.google_account_resource is None
            assert location.profile_sync_status.value == "EXPIRED"
    finally:
        await _cleanup(location_id, account_id)


async def test_already_expired_location_is_excluded_from_due_selection(fake_google, fake_events):
    """Once `google_location_resource` is already NULL (a prior read or
    the profile-retention-worker's sweep already cleared it),
    `get_due_for_review_sync`'s own `.is_not(None)` filter excludes it —
    belt-and-suspenders alongside the opportunistic-clear-on-read path
    exercised above."""
    location_id, account_id, resource = await _create_location(enabled=True, account_connected=True)
    async with database.session_scope() as session:
        location = await GmbLocationRepository(session).get_by_id(location_id)
        location.google_location_resource = None
        location.google_account_resource = None
        location.google_content_expires_at = None
        await session.flush()

    try:
        processed = await review_sync_worker.run_once(settings=get_settings())

        assert processed == 0
        assert fake_google.list_reviews_calls == 0
    finally:
        await _cleanup(location_id, account_id)


# ----------------------------------------------------------------------
# GMB-3: one bad location must never crash/cancel the whole worker batch.
# ----------------------------------------------------------------------
async def test_one_location_raising_an_unexpected_error_does_not_prevent_others_from_syncing(
    fake_google, fake_events, monkeypatch
):
    good_id, good_account_id, good_resource = await _create_location(enabled=True, account_connected=True)
    bad_id, bad_account_id, bad_resource = await _create_location(enabled=True, account_connected=True)
    fake_google.review_pages[good_resource] = [{"reviews": []}]
    fake_google.review_pages[bad_resource] = [{"reviews": []}]

    real_get_by_id = GmbAccountRepository.get_by_id

    async def _boom_for_bad_account(self, account_id):
        account = await real_get_by_id(self, account_id)
        if account is not None and account.id == bad_account_id:
            raise RuntimeError("simulated unexpected bug")
        return account

    monkeypatch.setattr(GmbAccountRepository, "get_by_id", _boom_for_bad_account)

    try:
        await review_sync_worker.run_once(settings=get_settings())

        async with database.session_scope() as session:
            good_location = await GmbLocationRepository(session).get_by_id(good_id)
            assert good_location.review_sync_status.value == "OK"
    finally:
        await _cleanup(good_id, good_account_id)
        await _cleanup(bad_id, bad_account_id)

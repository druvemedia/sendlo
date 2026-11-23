"""Service-layer tests for `ReviewSyncService`, run against the real
(migrated) `gmb` schema with a `FakeGoogleBusinessProfileClient` standing
in for Google and a `FakeEventPublisher` capturing what would have been
published. Covers: new/duplicate/updated/unchanged detection, pagination,
401/403/404/429/5xx handling, and token-refresh-failure disconnect.
"""

import uuid

import pytest

from app.core.config import Settings, get_settings
from app.models.enums import ReviewSyncStatus
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_review_repository import GmbReviewRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.google_client import (
    GoogleAuthExpiredError,
    GoogleOAuthConfigurationError,
    GoogleOAuthMalformedResponseError,
    GoogleOAuthTransientError,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
)
from app.services.location_service import LocationService
from app.services.oauth_service import GmbOAuthService
from app.services.review_sync_service import ReviewSyncService
from sendlo_shared.exceptions import ExternalServiceException
from tests.fake_event_publisher import FakeEventPublisher
from tests.fake_google_client import FakeGoogleBusinessProfileClient

pytestmark = pytest.mark.asyncio

_LOCATION_RESOURCE = "accounts/12345/locations/67890"


def _fast_retry_settings(**overrides) -> Settings:
    """A `Settings` instance identical to the real one except for fast,
    deterministic retry timing — keeps retry-path tests from actually
    sleeping for realistic backoff durations. Only the overridden fields
    are passed as kwargs (pydantic-settings requires alias-name kwargs);
    every other field keeps its normal default/`.env` value, same
    construction style as `test_google_client_reviews.py`'s `_make_client`.
    """
    kwargs = {
        "GMB_REVIEW_SYNC_RETRY_BASE_SECONDS": 0,
        "GMB_REVIEW_SYNC_RETRY_MAX_SECONDS": 0,
        "GMB_REVIEW_SYNC_MAX_RETRIES": 2,
    }
    kwargs.update(overrides)
    return Settings(**kwargs)


def _review(
    *, review_id="rev-1", rating="FIVE", comment="Great!", update_time="2026-08-01T00:00:00Z", create_time=None
) -> dict:
    return {
        "name": f"{_LOCATION_RESOURCE}/reviews/{review_id}",
        "reviewId": review_id,
        "reviewer": {"displayName": "Jane D.", "isAnonymous": False},
        "starRating": rating,
        "comment": comment,
        "createTime": create_time or update_time,
        "updateTime": update_time,
    }


async def _setup(db_session, *, google_client=None, settings=None):
    client = google_client or FakeGoogleBusinessProfileClient()
    settings = settings or get_settings()
    user_id = uuid.uuid4()

    account_repo = GmbAccountRepository(db_session)
    location_repo = GmbLocationRepository(db_session)
    review_repo = GmbReviewRepository(db_session)
    # Same wiring as `review_sync_worker._sync_one_location`: the OAuth
    # service owns dead-grant retirement and its `gmb.status.changed` event.
    events = FakeEventPublisher()
    oauth_service = GmbOAuthService(
        settings=settings,
        oauth_state_repo=OAuthStateRepository(db_session),
        gmb_account_repo=account_repo,
        google_client=client,
        event_publisher=events,
    )
    url = await oauth_service.create_connect_request(user_id=user_id)
    state = url.split("state=")[1]
    account = await oauth_service.handle_callback(code="auth-code", state=state)

    location_service = LocationService(
        settings=settings,
        gmb_account_repo=account_repo,
        gmb_location_repo=location_repo,
        google_client=client,
        oauth_service=oauth_service,
    )
    locations = await location_service.discover_locations(user_id=user_id, account_id=account.id)
    location = await location_service.enable_location(user_id=user_id, location_id=locations[0].id)

    sync_service = ReviewSyncService(
        settings=settings,
        oauth_service=oauth_service,
        google_client=client,
        account_repo=account_repo,
        location_repo=location_repo,
        review_repo=review_repo,
        event_publisher=events,
    )
    return sync_service, location, account, review_repo, events, client


async def test_new_review_is_inserted_and_event_published(db_session):
    client = FakeGoogleBusinessProfileClient()
    sync_service, location, account, review_repo, events, client = await _setup(db_session, google_client=client)
    client.review_pages[_LOCATION_RESOURCE] = [{"reviews": [_review()]}]

    result = await sync_service.sync_location(location=location, account=account)

    assert result.new_count == 1
    assert result.updated_count == 0
    assert result.status == ReviewSyncStatus.OK
    stored = await review_repo.get_by_location_and_google_id(location.id, "rev-1")
    assert stored is not None
    assert stored.comment == "Great!"
    assert stored.star_rating == 5
    assert stored.reply_state == "DISCOVERED"
    assert len(events.published) == 1
    assert events.published[0].event_name == "gmb.review.discovered"
    assert events.published[0].is_new is True
    assert events.published[0].google_review_id == "rev-1"


async def test_duplicate_sync_does_not_duplicate_row_or_event(db_session):
    client = FakeGoogleBusinessProfileClient()
    sync_service, location, account, review_repo, events, client = await _setup(db_session, google_client=client)
    client.review_pages[_LOCATION_RESOURCE] = [{"reviews": [_review()]}]
    await sync_service.sync_location(location=location, account=account)

    client.review_pages[_LOCATION_RESOURCE] = [{"reviews": [_review()]}]  # identical updateTime
    result = await sync_service.sync_location(location=location, account=account)

    assert result.new_count == 0
    assert result.unchanged_count == 1
    reviews, total = await review_repo.list_for_location(gmb_location_id=location.id, offset=0, limit=10)
    assert total == 1
    assert len(events.published) == 1  # only from the first sync


async def test_updated_review_updates_row_and_publishes_event(db_session):
    client = FakeGoogleBusinessProfileClient()
    sync_service, location, account, review_repo, events, client = await _setup(db_session, google_client=client)
    client.review_pages[_LOCATION_RESOURCE] = [{"reviews": [_review(update_time="2026-08-01T00:00:00Z")]}]
    await sync_service.sync_location(location=location, account=account)

    client.review_pages[_LOCATION_RESOURCE] = [
        {"reviews": [_review(comment="Edited comment", update_time="2026-08-02T00:00:00Z")]}
    ]
    result = await sync_service.sync_location(location=location, account=account)

    assert result.new_count == 0
    assert result.updated_count == 1
    stored = await review_repo.get_by_location_and_google_id(location.id, "rev-1")
    assert stored.comment == "Edited comment"
    assert len(events.published) == 2
    assert events.published[1].is_new is False


async def test_pagination_processes_all_pages(db_session):
    client = FakeGoogleBusinessProfileClient()
    sync_service, location, account, review_repo, events, client = await _setup(db_session, google_client=client)
    client.review_pages[_LOCATION_RESOURCE] = [
        {"reviews": [_review(review_id="rev-1")], "nextPageToken": "page-2"},
        {"reviews": [_review(review_id="rev-2")], "nextPageToken": "page-3"},
        {"reviews": [_review(review_id="rev-3")]},
    ]

    result = await sync_service.sync_location(location=location, account=account)

    assert result.pages_fetched == 3
    assert result.new_count == 3
    reviews, total = await review_repo.list_for_location(gmb_location_id=location.id, offset=0, limit=10)
    assert total == 3
    # page tokens were passed through in order
    assert [pt for _, pt in client.list_reviews_call_log] == [None, "page-2", "page-3"]


async def test_pagination_stops_on_missing_next_token(db_session):
    client = FakeGoogleBusinessProfileClient()
    sync_service, location, account, review_repo, events, client = await _setup(db_session, google_client=client)
    client.review_pages[_LOCATION_RESOURCE] = [{"reviews": [_review()]}]  # no nextPageToken

    result = await sync_service.sync_location(location=location, account=account)

    assert result.pages_fetched == 1


async def test_pagination_respects_max_pages_safety_cap(db_session):
    settings = _fast_retry_settings(GMB_REVIEW_SYNC_MAX_PAGES=2)
    client = FakeGoogleBusinessProfileClient()
    sync_service, location, account, review_repo, events, client = await _setup(
        db_session, google_client=client, settings=settings
    )
    # Every page claims there's a next page — without the cap this would loop forever.
    client.review_pages[_LOCATION_RESOURCE] = [
        {"reviews": [_review(review_id="rev-1")], "nextPageToken": "page-2"},
        {"reviews": [_review(review_id="rev-2")], "nextPageToken": "page-3"},
        {"reviews": [_review(review_id="rev-3")], "nextPageToken": "page-4"},
    ]

    result = await sync_service.sync_location(location=location, account=account)

    assert result.pages_fetched == 2
    assert result.status == ReviewSyncStatus.OK  # hitting the safety cap is not a failure


async def test_401_forces_refresh_and_retries_successfully(db_session):
    client = FakeGoogleBusinessProfileClient()
    sync_service, location, account, review_repo, events, client = await _setup(db_session, google_client=client)
    client.review_pages[_LOCATION_RESOURCE] = [
        GoogleAuthExpiredError("token rejected"),
        {"reviews": [_review()]},
    ]

    result = await sync_service.sync_location(location=location, account=account)

    assert result.status == ReviewSyncStatus.OK
    assert result.new_count == 1
    assert client.refresh_calls == 1


async def test_401_refresh_failure_disconnects_account_and_publishes_status_changed(db_session):
    client = FakeGoogleBusinessProfileClient()
    client.refresh_should_fail = True
    sync_service, location, account, review_repo, events, client = await _setup(db_session, google_client=client)
    client.review_pages[_LOCATION_RESOURCE] = [GoogleAuthExpiredError("token rejected")]

    result = await sync_service.sync_location(location=location, account=account)

    assert result.status == ReviewSyncStatus.FAILED
    reloaded = await GmbAccountRepository(db_session).get_by_id(account.id)
    assert reloaded.connected is False
    status_events = [e for e in events.published if e.event_name == "gmb.status.changed"]
    assert len(status_events) == 1
    assert status_events[0].connected is False
    assert status_events[0].token_expired is True


async def test_403_is_not_retried_and_marks_failed(db_session):
    client = FakeGoogleBusinessProfileClient()
    sync_service, location, account, review_repo, events, client = await _setup(db_session, google_client=client)
    client.review_pages[_LOCATION_RESOURCE] = [GooglePermissionDeniedError("access not approved")]

    result = await sync_service.sync_location(location=location, account=account)

    assert result.status == ReviewSyncStatus.FAILED
    assert client.list_reviews_calls == 1  # no retry


async def test_404_is_not_retried(db_session):
    client = FakeGoogleBusinessProfileClient()
    sync_service, location, account, review_repo, events, client = await _setup(db_session, google_client=client)
    client.review_pages[_LOCATION_RESOURCE] = [GoogleResourceNotFoundError("gone")]

    result = await sync_service.sync_location(location=location, account=account)

    assert result.status == ReviewSyncStatus.FAILED
    assert client.list_reviews_calls == 1


async def test_429_is_retried_then_succeeds(db_session):
    settings = _fast_retry_settings()
    client = FakeGoogleBusinessProfileClient()
    sync_service, location, account, review_repo, events, client = await _setup(
        db_session, google_client=client, settings=settings
    )
    client.review_pages[_LOCATION_RESOURCE] = [
        GoogleRateLimitedError("rate limited", retry_after_seconds=0),
        {"reviews": [_review()]},
    ]

    result = await sync_service.sync_location(location=location, account=account)

    assert result.status == ReviewSyncStatus.OK
    assert result.new_count == 1
    assert client.list_reviews_calls == 2


async def test_429_retries_exhausted_marks_failed(db_session):
    settings = _fast_retry_settings(GMB_REVIEW_SYNC_MAX_RETRIES=2)
    client = FakeGoogleBusinessProfileClient()
    sync_service, location, account, review_repo, events, client = await _setup(
        db_session, google_client=client, settings=settings
    )
    client.review_pages[_LOCATION_RESOURCE] = [
        GoogleRateLimitedError("rate limited", retry_after_seconds=0),
        GoogleRateLimitedError("rate limited", retry_after_seconds=0),
        GoogleRateLimitedError("rate limited", retry_after_seconds=0),
    ]

    result = await sync_service.sync_location(location=location, account=account)

    assert result.status == ReviewSyncStatus.FAILED
    assert result.error is not None


async def test_5xx_retried_then_succeeds(db_session):
    settings = _fast_retry_settings()
    client = FakeGoogleBusinessProfileClient()
    sync_service, location, account, review_repo, events, client = await _setup(
        db_session, google_client=client, settings=settings
    )
    client.review_pages[_LOCATION_RESOURCE] = [
        ExternalServiceException("Google reviews.list failed (500)"),
        {"reviews": [_review()]},
    ]

    result = await sync_service.sync_location(location=location, account=account)

    assert result.status == ReviewSyncStatus.OK
    assert result.new_count == 1


async def test_failure_after_first_successful_page_marks_partial_not_failed(db_session):
    settings = _fast_retry_settings(GMB_REVIEW_SYNC_MAX_RETRIES=0)
    client = FakeGoogleBusinessProfileClient()
    sync_service, location, account, review_repo, events, client = await _setup(
        db_session, google_client=client, settings=settings
    )
    client.review_pages[_LOCATION_RESOURCE] = [
        {"reviews": [_review(review_id="rev-1")], "nextPageToken": "page-2"},
        GooglePermissionDeniedError("revoked mid-walk"),
    ]

    result = await sync_service.sync_location(location=location, account=account)

    assert result.status == ReviewSyncStatus.PARTIAL
    assert result.new_count == 1  # the first page's review is still persisted


async def test_first_page_failure_marks_failed_not_partial(db_session):
    settings = _fast_retry_settings(GMB_REVIEW_SYNC_MAX_RETRIES=0)
    client = FakeGoogleBusinessProfileClient()
    sync_service, location, account, review_repo, events, client = await _setup(
        db_session, google_client=client, settings=settings
    )
    client.review_pages[_LOCATION_RESOURCE] = [GooglePermissionDeniedError("no access")]

    result = await sync_service.sync_location(location=location, account=account)

    assert result.status == ReviewSyncStatus.FAILED


async def test_empty_page_is_handled_cleanly(db_session):
    client = FakeGoogleBusinessProfileClient()
    sync_service, location, account, review_repo, events, client = await _setup(db_session, google_client=client)
    client.review_pages[_LOCATION_RESOURCE] = [{"reviews": []}]

    result = await sync_service.sync_location(location=location, account=account)

    assert result.status == ReviewSyncStatus.OK
    assert result.new_count == 0
    assert result.pages_fetched == 1


# ----------------------------------------------------------------------
# GMB-3: an unclassified/unexpected error (malformed data `_upsert_review`
# didn't anticipate, a bug, etc.) must still land as a sanitized FAILED/
# PARTIAL status on THIS location — `sync_location`'s own docstring already
# claims "never raises"; before this fix that only held for
# `ExternalServiceException`, not for a genuinely unexpected exception,
# which would have propagated out and (per `review_sync_worker.py`'s
# `run_once`) crashed every other location's sync in the same batch.
# ----------------------------------------------------------------------
async def test_unexpected_error_on_first_page_marks_failed_not_raised(db_session):
    client = FakeGoogleBusinessProfileClient()
    sync_service, location, account, review_repo, events, client = await _setup(db_session, google_client=client)
    client.review_pages[_LOCATION_RESOURCE] = [ValueError("Invalid isoformat string: 'not-a-real-timestamp'")]

    result = await sync_service.sync_location(location=location, account=account)

    assert result.status == ReviewSyncStatus.FAILED
    assert result.error == "Unexpected error during review sync"
    assert "not-a-real-timestamp" not in result.error  # never echoes the raw exception text


async def test_unexpected_error_after_first_page_marks_partial_not_raised(db_session):
    client = FakeGoogleBusinessProfileClient()
    sync_service, location, account, review_repo, events, client = await _setup(db_session, google_client=client)
    client.review_pages[_LOCATION_RESOURCE] = [
        {"reviews": [_review(review_id="rev-1")], "nextPageToken": "page-2"},
        RuntimeError("unexpected bug"),
    ]

    result = await sync_service.sync_location(location=location, account=account)

    assert result.status == ReviewSyncStatus.PARTIAL
    assert result.new_count == 1  # the first page's review is still persisted


# ----------------------------------------------------------------------
# GMB-3 fix: `last_review_sync_at` must only advance on real progress
# (OK/PARTIAL), matching the "never update on failure" contract this
# codebase already established for `GmbLocation.last_profile_synced_at`
# (see that field's own docstring) — a total FAILED attempt must not make
# stale data look freshly synced. `next_review_sync_at` still always
# advances (success or failure) so a failed location is retried later
# rather than looping tightly or getting stuck.
# ----------------------------------------------------------------------
async def test_total_failure_does_not_update_last_review_sync_at(db_session):
    client = FakeGoogleBusinessProfileClient()
    sync_service, location, account, review_repo, events, client = await _setup(db_session, google_client=client)
    assert location.last_review_sync_at is None  # never synced yet

    client.review_pages[_LOCATION_RESOURCE] = [GooglePermissionDeniedError("no access")]
    result = await sync_service.sync_location(location=location, account=account)

    assert result.status == ReviewSyncStatus.FAILED
    assert location.last_review_sync_at is None
    assert location.next_review_sync_at is not None  # still scheduled for a future retry


async def test_a_later_total_failure_does_not_erase_a_prior_success_timestamp(db_session):
    client = FakeGoogleBusinessProfileClient()
    sync_service, location, account, review_repo, events, client = await _setup(db_session, google_client=client)
    client.review_pages[_LOCATION_RESOURCE] = [{"reviews": [_review()]}]
    await sync_service.sync_location(location=location, account=account)
    first_success_at = location.last_review_sync_at
    assert first_success_at is not None

    client.review_pages[_LOCATION_RESOURCE] = [GooglePermissionDeniedError("revoked")]
    result = await sync_service.sync_location(location=location, account=account)

    assert result.status == ReviewSyncStatus.FAILED
    assert location.last_review_sync_at == first_success_at  # stale-but-valid timestamp untouched
    assert location.review_sync_status == ReviewSyncStatus.FAILED  # status still reflects the real outcome


async def test_partial_success_still_updates_last_review_sync_at(db_session):
    settings = _fast_retry_settings(GMB_REVIEW_SYNC_MAX_RETRIES=0)
    client = FakeGoogleBusinessProfileClient()
    sync_service, location, account, review_repo, events, client = await _setup(
        db_session, google_client=client, settings=settings
    )
    client.review_pages[_LOCATION_RESOURCE] = [
        {"reviews": [_review(review_id="rev-1")], "nextPageToken": "page-2"},
        GooglePermissionDeniedError("revoked mid-walk"),
    ]

    result = await sync_service.sync_location(location=location, account=account)

    assert result.status == ReviewSyncStatus.PARTIAL
    assert location.last_review_sync_at is not None


# ----------------------------------------------------------------------
# OAuth dead-grant handling (GMB invalid_grant fix). Retirement now happens
# inside `GmbOAuthService._refresh` for BOTH refresh triggers; nothing but a
# definitive `invalid_grant` ever disconnects an account.
# ----------------------------------------------------------------------
def _status_events(events):
    return [e for e in events.published if e.event_name == "gmb.status.changed"]


async def test_proactive_refresh_invalid_grant_disconnects_account_and_publishes_once(db_session):
    """The production incident path: the stored access token has expired, so
    the PROACTIVE refresh fails with invalid_grant. Previously this never
    disconnected the account, so every worker cycle retried the dead grant."""
    from datetime import datetime, timedelta, timezone

    client = FakeGoogleBusinessProfileClient()
    sync_service, location, account, review_repo, events, client = await _setup(db_session, google_client=client)
    account.token_expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    await db_session.flush()
    client.refresh_should_fail = True

    result = await sync_service.sync_location(location=location, account=account)

    assert result.status == ReviewSyncStatus.FAILED
    assert "Reconnect the Google account" in result.error
    assert "oauth2.googleapis.com" not in result.error
    reloaded = await GmbAccountRepository(db_session).get_locked_by_id(account.id)
    assert reloaded.connected is False
    [event] = _status_events(events)
    assert event.connected is False and event.token_expired is True and event.gmb_account_id == str(account.id)


@pytest.mark.parametrize(
    "refresh_error",
    [
        GoogleOAuthTransientError("Google's sign-in service is temporarily unavailable.", grant_type="refresh_token", http_status=503),
        GoogleOAuthTransientError("Google's sign-in service is temporarily unavailable.", grant_type="refresh_token", oauth_error="timeout"),
        GoogleOAuthConfigurationError("config", grant_type="refresh_token", http_status=401, oauth_error="invalid_client"),
        GoogleOAuthMalformedResponseError("malformed", grant_type="refresh_token", http_status=200),
    ],
    ids=["503", "timeout", "invalid_client", "malformed"],
)
async def test_forced_refresh_non_grant_failure_never_disconnects(db_session, refresh_error):
    """Regression for the over-broad disconnect: a 401 from reviews.list forces
    a refresh; if THAT fails for a transient or configuration reason the
    account's grant is still valid and must stay connected."""
    client = FakeGoogleBusinessProfileClient()
    sync_service, location, account, review_repo, events, client = await _setup(db_session, google_client=client)
    client.review_pages[_LOCATION_RESOURCE] = [GoogleAuthExpiredError("token rejected")]
    client.refresh_error = refresh_error

    result = await sync_service.sync_location(location=location, account=account)

    assert result.status == ReviewSyncStatus.FAILED
    reloaded = await GmbAccountRepository(db_session).get_locked_by_id(account.id)
    assert reloaded.connected is True
    assert _status_events(events) == []


async def test_proactive_refresh_transient_failure_never_disconnects(db_session):
    from datetime import datetime, timedelta, timezone

    client = FakeGoogleBusinessProfileClient()
    sync_service, location, account, review_repo, events, client = await _setup(db_session, google_client=client)
    account.token_expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    await db_session.flush()
    client.refresh_error = GoogleOAuthTransientError("unavailable", grant_type="refresh_token", http_status=500)

    result = await sync_service.sync_location(location=location, account=account)

    assert result.status == ReviewSyncStatus.FAILED
    assert (await GmbAccountRepository(db_session).get_locked_by_id(account.id)).connected is True
    assert _status_events(events) == []

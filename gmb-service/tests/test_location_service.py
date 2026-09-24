"""Service-layer tests for `LocationService`."""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.core.config import get_settings
from app.models.enums import GmbProfileSyncStatus
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.google_client import (
    GoogleAuthExpiredError,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
)
from app.services.location_service import LocationService, _bare_location_resource, _qualified_location_resource
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.exceptions import ExternalServiceException, NotFoundException
from tests.fake_google_client import FakeGoogleBusinessProfileClient

pytestmark = pytest.mark.asyncio


async def _connected_account(db_session, google_client, user_id):
    oauth_service = GmbOAuthService(
        settings=get_settings(),
        oauth_state_repo=OAuthStateRepository(db_session),
        gmb_account_repo=GmbAccountRepository(db_session),
        google_client=google_client,
    )
    url = await oauth_service.create_connect_request(user_id=user_id)
    state = url.split("state=")[1]
    return await oauth_service.handle_callback(code="auth-code", state=state), oauth_service


def _make_location_service(db_session, google_client, oauth_service, *, settings=None) -> LocationService:
    return LocationService(
        settings=settings or get_settings(),
        gmb_account_repo=GmbAccountRepository(db_session),
        gmb_location_repo=GmbLocationRepository(db_session),
        google_client=google_client,
        oauth_service=oauth_service,
    )


async def test_discover_locations_upserts_and_returns_locations(db_session):
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    account, oauth_service = await _connected_account(db_session, client, user_id)
    service = _make_location_service(db_session, client, oauth_service)

    locations = await service.discover_locations(user_id=user_id, account_id=account.id)

    assert len(locations) == 1
    assert locations[0].google_location_resource == "accounts/12345/locations/67890"
    assert locations[0].display_name == "Fake Location"
    assert locations[0].enabled is False
    assert locations[0].is_verified is True


async def test_discover_locations_is_idempotent(db_session):
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    account, oauth_service = await _connected_account(db_session, client, user_id)
    service = _make_location_service(db_session, client, oauth_service)

    first = await service.discover_locations(user_id=user_id, account_id=account.id)
    second = await service.discover_locations(user_id=user_id, account_id=account.id)

    assert len(second) == 1
    assert second[0].id == first[0].id


async def test_discover_locations_rejects_other_users_account(db_session):
    client = FakeGoogleBusinessProfileClient()
    account, oauth_service = await _connected_account(db_session, client, uuid.uuid4())
    service = _make_location_service(db_session, client, oauth_service)

    with pytest.raises(NotFoundException):
        await service.discover_locations(user_id=uuid.uuid4(), account_id=account.id)


async def test_enable_then_disable_location(db_session):
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    account, oauth_service = await _connected_account(db_session, client, user_id)
    service = _make_location_service(db_session, client, oauth_service)
    locations = await service.discover_locations(user_id=user_id, account_id=account.id)
    location_id = locations[0].id

    enabled = await service.enable_location(user_id=user_id, location_id=location_id)
    assert enabled.enabled is True

    disabled = await service.disable_location(user_id=user_id, location_id=location_id)
    assert disabled.enabled is False


async def test_enable_location_rejects_other_users_location(db_session):
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    account, oauth_service = await _connected_account(db_session, client, user_id)
    service = _make_location_service(db_session, client, oauth_service)
    locations = await service.discover_locations(user_id=user_id, account_id=account.id)

    with pytest.raises(NotFoundException):
        await service.enable_location(user_id=uuid.uuid4(), location_id=locations[0].id)


# ----------------------------------------------------------------------
# GMB-1: multiple Business Profile accounts under one Google identity
# ----------------------------------------------------------------------
async def test_discover_locations_zero_business_accounts(db_session):
    client = FakeGoogleBusinessProfileClient()
    client.business_accounts = []  # `or` in __init__ treats [] as falsy -> set after construction
    user_id = uuid.uuid4()
    account, oauth_service = await _connected_account(db_session, client, user_id)
    service = _make_location_service(db_session, client, oauth_service)

    locations = await service.discover_locations(user_id=user_id, account_id=account.id)

    assert locations == []


async def test_discover_locations_spans_multiple_business_accounts(db_session):
    """A single Google identity can see locations under more than one
    Business Profile 'account' — discovery must flatten all of them, not
    just the first."""
    client = FakeGoogleBusinessProfileClient(
        business_accounts=[{"name": "accounts/1"}, {"name": "accounts/2"}],
        locations_by_account={
            "accounts/1": [{"name": "locations/aaa", "title": "Loc A"}],
            "accounts/2": [{"name": "locations/bbb", "title": "Loc B"}],
        },
    )
    user_id = uuid.uuid4()
    account, oauth_service = await _connected_account(db_session, client, user_id)
    service = _make_location_service(db_session, client, oauth_service)

    locations = await service.discover_locations(user_id=user_id, account_id=account.id)

    resources = {l.google_location_resource for l in locations}
    assert resources == {"accounts/1/locations/aaa", "accounts/2/locations/bbb"}


async def test_discover_locations_skips_inaccessible_account_but_keeps_others(db_session, monkeypatch):
    """One Business Profile account being permission-denied must not abort
    discovery of the user's other accessible accounts."""
    client = FakeGoogleBusinessProfileClient(
        business_accounts=[{"name": "accounts/1"}, {"name": "accounts/2"}],
        locations_by_account={"accounts/2": [{"name": "locations/bbb", "title": "Loc B"}]},
    )
    user_id = uuid.uuid4()
    account, oauth_service = await _connected_account(db_session, client, user_id)
    service = _make_location_service(db_session, client, oauth_service)

    real_list_locations = client.list_locations

    async def flaky_list_locations(*, access_token, account_resource):
        if account_resource == "accounts/1":
            raise GooglePermissionDeniedError("no access to accounts/1")
        return await real_list_locations(access_token=access_token, account_resource=account_resource)

    monkeypatch.setattr(client, "list_locations", flaky_list_locations)

    locations = await service.discover_locations(user_id=user_id, account_id=account.id)

    assert len(locations) == 1
    assert locations[0].google_location_resource == "accounts/2/locations/bbb"


async def test_discover_locations_skips_account_not_found(db_session, monkeypatch):
    client = FakeGoogleBusinessProfileClient(
        business_accounts=[{"name": "accounts/1"}, {"name": "accounts/2"}],
        locations_by_account={"accounts/2": [{"name": "locations/bbb", "title": "Loc B"}]},
    )
    user_id = uuid.uuid4()
    account, oauth_service = await _connected_account(db_session, client, user_id)
    service = _make_location_service(db_session, client, oauth_service)

    real_list_locations = client.list_locations

    async def flaky_list_locations(*, access_token, account_resource):
        if account_resource == "accounts/1":
            raise GoogleResourceNotFoundError("accounts/1 no longer exists")
        return await real_list_locations(access_token=access_token, account_resource=account_resource)

    monkeypatch.setattr(client, "list_locations", flaky_list_locations)

    locations = await service.discover_locations(user_id=user_id, account_id=account.id)

    assert len(locations) == 1


# ----------------------------------------------------------------------
# GMB-1: resource-name qualification (Google returns a bare `name` for
# locations — see `_qualified_location_resource`'s docstring)
# ----------------------------------------------------------------------
async def test_qualified_location_resource_prefixes_a_bare_name():
    assert (
        _qualified_location_resource(account_resource="accounts/12345", raw_name="locations/67890")
        == "accounts/12345/locations/67890"
    )


async def test_qualified_location_resource_does_not_double_prefix():
    assert (
        _qualified_location_resource(
            account_resource="accounts/12345", raw_name="accounts/12345/locations/67890"
        )
        == "accounts/12345/locations/67890"
    )


async def test_discover_locations_qualifies_a_bare_google_location_name(db_session):
    """End-to-end proof that a bare `name` (what Google's Business
    Information API v1 actually documents returning) is stored fully
    qualified — protects Phase 2's `review_sync_service.py`, which needs
    the full path."""
    client = FakeGoogleBusinessProfileClient(
        locations_by_account={"accounts/12345": [{"name": "locations/999", "title": "Bare Name Loc"}]}
    )
    user_id = uuid.uuid4()
    account, oauth_service = await _connected_account(db_session, client, user_id)
    service = _make_location_service(db_session, client, oauth_service)

    locations = await service.discover_locations(user_id=user_id, account_id=account.id)

    assert locations[0].google_location_resource == "accounts/12345/locations/999"


# ----------------------------------------------------------------------
# GMB-2: `_bare_location_resource` — inverse of `_qualified_location_resource`
# ----------------------------------------------------------------------
async def test_bare_location_resource_strips_account_prefix():
    assert _bare_location_resource("accounts/12345/locations/67890") == "locations/67890"


async def test_bare_location_resource_passes_through_already_bare_value():
    assert _bare_location_resource("locations/67890") == "locations/67890"


async def test_bare_and_qualified_resource_round_trip():
    qualified = _qualified_location_resource(account_resource="accounts/999", raw_name="locations/111")
    assert _bare_location_resource(qualified) == "locations/111"


# ----------------------------------------------------------------------
# GMB-2: initial profile sync, triggered by `enable_location`
# ----------------------------------------------------------------------
async def _discover_one_location(db_session, client, user_id):
    account, oauth_service = await _connected_account(db_session, client, user_id)
    service = _make_location_service(db_session, client, oauth_service)
    locations = await service.discover_locations(user_id=user_id, account_id=account.id)
    return service, locations[0]


async def test_successful_sync_persists_normalized_profile_state(db_session):
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    assert enabled.phone_number == "+1 555-0100"
    assert enabled.website_uri == "https://fake-location.example.com"
    assert enabled.primary_category_name == "Restaurant"
    assert enabled.regular_hours["periods"][0]["openDay"] == "MONDAY"
    assert enabled.business_status == "OPEN"
    assert enabled.place_id == "ChIJfake12345"
    assert enabled.profile_sync_status == GmbProfileSyncStatus.OK
    assert enabled.profile_sync_error is None


async def test_successful_sync_updates_last_profile_synced_at(db_session):
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    assert location.last_profile_synced_at is None

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    assert enabled.last_profile_synced_at is not None


async def test_failed_sync_does_not_erase_valid_last_known_data(db_session, monkeypatch):
    """First enable succeeds and persists a profile snapshot; a second
    sync attempt that fails must leave that snapshot untouched."""
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    first = await service.enable_location(user_id=user_id, location_id=location.id)
    assert first.phone_number == "+1 555-0100"
    first_synced_at = first.last_profile_synced_at

    async def failing_get_location(*, access_token, location_resource):
        raise GooglePermissionDeniedError("no longer accessible")

    monkeypatch.setattr(client, "get_location", failing_get_location)

    second = await service.enable_location(user_id=user_id, location_id=location.id)

    assert second.phone_number == "+1 555-0100"  # untouched
    assert second.last_profile_synced_at == first_synced_at  # not advanced
    assert second.profile_sync_status == GmbProfileSyncStatus.FAILED
    assert second.profile_sync_error is not None


async def test_sanitized_error_persisted_on_failure(db_session, monkeypatch):
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)

    async def failing_get_location(*, access_token, location_resource):
        raise GooglePermissionDeniedError("Google denied access (403): PERMISSION_DENIED: insufficient scope")

    monkeypatch.setattr(client, "get_location", failing_get_location)

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    assert enabled.profile_sync_status == GmbProfileSyncStatus.FAILED
    assert "PERMISSION_DENIED" in enabled.profile_sync_error
    # No token, no Authorization header, no raw response body ever enters
    # the persisted error text.
    assert "Bearer" not in enabled.profile_sync_error
    assert "fake-access-token" not in enabled.profile_sync_error


async def test_404_does_not_delete_local_mapping_or_disable_location(db_session, monkeypatch):
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)

    async def not_found_get_location(*, access_token, location_resource):
        raise GoogleResourceNotFoundError("location no longer exists")

    monkeypatch.setattr(client, "get_location", not_found_get_location)

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    assert enabled.enabled is True  # still enabled — a sync failure never disables
    assert enabled.profile_sync_status == GmbProfileSyncStatus.FAILED
    # the row itself still exists and is retrievable
    still_there = await GmbLocationRepository(db_session).get_by_id(location.id)
    assert still_there is not None


async def test_retry_after_transient_401_succeeds(db_session, monkeypatch):
    """One forced-refresh-and-retry on 401, mirroring
    `review_sync_service.py`'s established pattern."""
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)

    call_count = {"n": 0}
    real_get_location = client.get_location

    async def flaky_once(*, access_token, location_resource):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise GoogleAuthExpiredError("token expired")
        return await real_get_location(access_token=access_token, location_resource=location_resource)

    monkeypatch.setattr(client, "get_location", flaky_once)

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    assert enabled.profile_sync_status == GmbProfileSyncStatus.OK
    assert call_count["n"] == 2
    assert client.refresh_calls == 1


async def test_second_401_after_refresh_is_recorded_as_failure(db_session, monkeypatch):
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)

    async def always_401(*, access_token, location_resource):
        raise GoogleAuthExpiredError("still expired")

    monkeypatch.setattr(client, "get_location", always_401)

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    assert enabled.profile_sync_status == GmbProfileSyncStatus.FAILED
    assert client.refresh_calls == 1  # exactly one retry attempt, not unbounded


async def test_idempotent_repeated_sync(db_session):
    """Calling enable (and therefore sync) repeatedly must not create
    duplicate rows and must converge deterministically."""
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)

    first = await service.enable_location(user_id=user_id, location_id=location.id)
    second = await service.enable_location(user_id=user_id, location_id=location.id)

    assert first.id == second.id
    all_for_account = await GmbLocationRepository(db_session).list_for_account(location.gmb_account_id)
    assert len(all_for_account) == 1


async def test_disabled_location_profile_is_never_synced_by_discovery_alone(db_session):
    """Discovery alone (without an explicit enable) must not trigger a
    profile sync — only the explicit selection action does."""
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    _, location = await _discover_one_location(db_session, client, user_id)

    assert location.profile_sync_status == GmbProfileSyncStatus.PENDING
    assert location.last_profile_synced_at is None
    assert client.get_location_calls == 0


async def test_disable_does_not_trigger_a_profile_sync(db_session):
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    await service.enable_location(user_id=user_id, location_id=location.id)
    calls_after_enable = client.get_location_calls

    await service.disable_location(user_id=user_id, location_id=location.id)

    assert client.get_location_calls == calls_after_enable


async def test_permanently_closed_status_represented_correctly(db_session):
    client = FakeGoogleBusinessProfileClient(
        profile_by_resource={"locations/67890": {"openInfo": {"status": "CLOSED_PERMANENTLY"}}}
    )
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    assert enabled.business_status == "CLOSED_PERMANENTLY"


async def test_missing_business_status_is_not_coerced_to_closed(db_session):
    client = FakeGoogleBusinessProfileClient(profile_by_resource={"locations/67890": {"title": "No status"}})
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    assert enabled.business_status is None
    assert enabled.profile_sync_status == GmbProfileSyncStatus.OK


async def test_concurrent_sync_final_state_is_deterministic_slower_failure_does_not_overwrite_success(
    db_session, monkeypatch
):
    """GMB-2 concurrency requirement: a slower, failing attempt that
    started before a faster, successful attempt must not overwrite that
    success once both eventually persist — the repository's anti-
    regression guard (compares `synced_at`/`attempted_at` against the
    row's current `last_profile_synced_at`) is what's under test here,
    exercised directly rather than via real asyncio concurrency (which
    can't be made deterministic in a unit test).
    """
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    _, location = await _discover_one_location(db_session, client, user_id)
    repo = GmbLocationRepository(db_session)

    now = datetime.now(timezone.utc)
    slower_attempt_started = now - timedelta(seconds=5)
    faster_attempt_synced = now

    # The FASTER attempt (which started later but finished first) succeeds first.
    await repo.save_profile_sync_success(
        location,
        display_name="Fresh Name",
        address=None,
        phone_number="+1 555-9999",
        website_uri=None,
        primary_category_name=None,
        regular_hours=None,
        business_status=None,
        place_id=None,
        service_items=None,
        synced_at=faster_attempt_synced,
        content_expires_at=faster_attempt_synced + timedelta(days=30),
    )

    # The SLOWER attempt (which started earlier) now finishes and reports
    # a failure — it must not clobber the newer success.
    await repo.save_profile_sync_failure(location, error="stale failure", attempted_at=slower_attempt_started)

    assert location.profile_sync_status == GmbProfileSyncStatus.OK
    assert location.phone_number == "+1 555-9999"
    assert location.profile_sync_error is None
    assert location.last_profile_synced_at == faster_attempt_synced


async def test_concurrent_sync_a_newer_failure_can_still_be_recorded_after_an_older_success(db_session):
    """The guard only blocks attempts OLDER than the current state — a
    genuinely newer attempt (started after the last success) reporting a
    failure must still be recorded (state must not get stuck reporting
    success forever just because it once succeeded)."""
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    _, location = await _discover_one_location(db_session, client, user_id)
    repo = GmbLocationRepository(db_session)

    first_success_at = datetime.now(timezone.utc) - timedelta(seconds=10)
    await repo.save_profile_sync_success(
        location,
        display_name="Name",
        address=None,
        phone_number=None,
        website_uri=None,
        primary_category_name=None,
        regular_hours=None,
        business_status=None,
        place_id=None,
        service_items=None,
        synced_at=first_success_at,
        content_expires_at=first_success_at + timedelta(days=30),
    )

    later_failure_at = datetime.now(timezone.utc)
    await repo.save_profile_sync_failure(location, error="a later, real failure", attempted_at=later_failure_at)

    assert location.profile_sync_status == GmbProfileSyncStatus.FAILED
    assert location.profile_sync_error == "a later, real failure"
    # last_profile_synced_at (last SUCCESS) is untouched by the failure
    assert location.last_profile_synced_at == first_success_at


async def test_missing_account_never_raises_out_of_enable(db_session, monkeypatch):
    """Defensive path: even if the FK'd account somehow can't be loaded,
    `_sync_profile` must not raise into `enable_location`'s caller."""
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)

    async def none_account(account_id):
        return None

    monkeypatch.setattr(service._accounts, "get_by_id", none_account)

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    assert enabled.enabled is True
    assert enabled.profile_sync_status == GmbProfileSyncStatus.FAILED


# ----------------------------------------------------------------------
# GMB-2 compliance: resource rediscovery after Content expiry.
#
# Once Business Profile API Content expires, EVERY identifying signal
# (resource ids, title, address, place id) is cleared together off the
# single shared `google_content_expires_at` clock — see `GmbLocation`'s
# module docstring. No safe deterministic matching signal survives, so a
# fresh discovery cannot be silently re-linked to the old, now-blank row:
# it creates a NEW row instead, and the old row is left as an orphaned
# shell (never deleted, never re-populated) until the business owner
# re-selects/enables the newly-discovered one. This is the accepted,
# documented trade-off, not a bug — see `LocationService.discover_locations`
# (unchanged by this compliance fix) and `GmbLocationRepository.upsert`'s
# match-by-`(gmb_account_id, google_location_resource)` lookup.
# ----------------------------------------------------------------------
async def _expire_location_content(db_session, location) -> None:
    """Simulates the FULL expiry lifecycle, not just the timestamp passing:
    sets `google_content_expires_at` into the past, then drives it through
    `_apply_content_expiry` (via a `now=`-bearing read, same as either the
    opportunistic read path or the retention worker's sweep would) so the
    row's identifiers are actually cleared — matching what a real expired
    row looks like by the time anyone calls `discover_locations` again."""
    location.google_content_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await db_session.flush()
    await GmbLocationRepository(db_session).get_by_id(location.id, now=datetime.now(timezone.utc))


async def test_valid_oauth_can_rediscover_accounts_after_content_expiry(db_session):
    """Content expiry lives on `GmbLocation`, not `GmbAccount` — the OAuth
    connection is untouched, so a fresh `discover_locations` call (which
    only needs a valid access token) succeeds exactly as it would for a
    never-before-discovered account."""
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    await _expire_location_content(db_session, location)

    rediscovered = await service.discover_locations(user_id=user_id, account_id=location.gmb_account_id)

    assert len(rediscovered) >= 1


async def test_valid_oauth_can_rediscover_locations_after_content_expiry(db_session):
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    await _expire_location_content(db_session, location)

    rediscovered = await service.discover_locations(user_id=user_id, account_id=location.gmb_account_id)

    fresh = next(l for l in rediscovered if l.google_location_resource is not None)
    assert fresh.google_location_resource == "accounts/12345/locations/67890"
    assert fresh.display_name == "Fake Location"


async def test_deterministic_matching_succeeds_when_content_has_not_expired(db_session):
    """Baseline (no expiry involved): re-running discovery while a
    location's Content is still current matches and updates the SAME row —
    this is the normal, safe case (already covered by
    `test_discover_locations_is_idempotent`; re-asserted here alongside the
    expired-case tests for contrast)."""
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)

    again = await service.discover_locations(user_id=user_id, account_id=location.gmb_account_id)

    assert len(again) == 1
    assert again[0].id == location.id


async def test_expired_location_rediscovery_creates_a_new_row_not_a_silent_relink(db_session):
    """Ambiguous matching (post-expiry) requires an explicit new selection
    rather than a guessed relink — a fresh discovery creates a second,
    distinct row instead of silently repopulating the old one."""
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    old_location_id = location.id
    await _expire_location_content(db_session, location)

    rediscovered = await service.discover_locations(user_id=user_id, account_id=location.gmb_account_id)

    assert len(rediscovered) == 2
    ids = {l.id for l in rediscovered}
    assert old_location_id in ids
    new_location = next(l for l in rediscovered if l.id != old_location_id)
    assert new_location.google_location_resource == "accounts/12345/locations/67890"
    assert new_location.enabled is False  # requires the owner's explicit re-selection, never auto-enabled


async def test_expired_google_identifiers_are_never_reused_by_a_new_discovery(db_session):
    """The old, expired row's identifiers stay NULL forever — a later
    discovery never writes fresh Google identifiers back onto it; it only
    ever creates/updates the NEW row that legitimately matched Google's
    current response."""
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    old_location_id = location.id
    await _expire_location_content(db_session, location)

    await service.discover_locations(user_id=user_id, account_id=location.gmb_account_id)

    repo = GmbLocationRepository(db_session)
    old_reloaded = await repo.get_by_id(old_location_id)
    assert old_reloaded.google_location_resource is None
    assert old_reloaded.google_account_resource is None
    assert old_reloaded.profile_sync_status == GmbProfileSyncStatus.EXPIRED

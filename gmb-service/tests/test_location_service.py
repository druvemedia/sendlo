"""Service-layer tests for `LocationService`."""

import uuid

import pytest

from app.core.config import get_settings
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.google_client import GooglePermissionDeniedError, GoogleResourceNotFoundError
from app.services.location_service import LocationService, _qualified_location_resource
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.exceptions import NotFoundException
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


def _make_location_service(db_session, google_client, oauth_service) -> LocationService:
    return LocationService(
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

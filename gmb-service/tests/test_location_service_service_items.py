"""GMB-10B-1: `service_items` sync — Google `serviceItems` (structured +
free-form) read via the SAME `locations.get` call, service-type-id ->
display-name resolution via a bounded `categories.batchGet`, and
persistence on `GmbLocation.service_items`.

Reuses `test_location_service.py`'s own connection/discovery helpers
rather than duplicating them, matching every other cross-file test import
already established in this suite (see `test_locations_api.py`,
`test_oauth_service.py`, etc.).

Organized into the 8 categories the GMB-10B-1 brief specified: Google
location fetch, structured services, free-form services, multiple
services, location isolation, refresh, performance, regression.
"""

import uuid

import pytest

from app.core.config import get_settings
from app.models.enums import GmbProfileSyncStatus
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.test_location_service import (
    _connected_account,
    _discover_one_location,
    _make_location_service,
)

pytestmark = pytest.mark.asyncio


def _profile(location_resource: str, **overrides) -> dict:
    """A minimal, valid `locations.get` response for `location_resource`
    (bare form), with just enough of the existing fields to satisfy
    `_sync_profile`'s other parsers — `service_items`-focused tests
    override only what they care about."""
    base = {
        "name": location_resource,
        "title": "Fake Location",
        "storefrontAddress": {"addressLines": ["123 Main St"], "locality": "Faketown"},
        "categories": {"primaryCategory": {"name": "categories/gcid:hair_salon", "displayName": "Hair Salon"}},
        "openInfo": {"status": "OPEN"},
        "metadata": {"placeId": "ChIJfake12345"},
    }
    base.update(overrides)
    return base


# ----------------------------------------------------------------------
# 1. Google location fetch (3)
# ----------------------------------------------------------------------
async def test_service_items_are_fetched_in_the_same_locations_get_call_not_a_separate_one(db_session):
    """No new Google call is introduced for `serviceItems` itself — it
    rides along in the existing `get_location` response. Only ONE
    `get_location` call happens per sync (the `categories.batchGet` call,
    tested separately, is the only NEW call GMB-10B-1 adds)."""
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    client.profile_by_resource["locations/67890"] = _profile(
        "locations/67890",
        serviceItems=[{"structuredServiceItem": {"serviceTypeId": "haircut"}}],
    )

    await service.enable_location(user_id=user_id, location_id=location.id)

    assert client.get_location_calls == 1


async def test_raw_service_items_response_round_trips_through_get_location(db_session):
    """`get_location` itself (the Google client, not the service layer)
    returns `serviceItems` untouched — confirms the readMask actually
    causes Google's response payload to be usable downstream."""
    client = FakeGoogleBusinessProfileClient()
    raw_items = [{"structuredServiceItem": {"serviceTypeId": "haircut"}}]
    client.profile_by_resource["locations/67890"] = _profile("locations/67890", serviceItems=raw_items)
    result = await client.get_location(access_token="tok", location_resource="locations/67890")
    assert result["serviceItems"] == raw_items


async def test_missing_service_items_in_response_results_in_null_not_error(db_session):
    """A `locations.get` response that omits `serviceItems` entirely
    (Google's field is Optional) must not raise or be treated as a
    parsing failure — `service_items` simply stays `None`."""
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    # default fixture profile has no "serviceItems" key at all
    enabled = await service.enable_location(user_id=user_id, location_id=location.id)
    assert enabled.profile_sync_status == GmbProfileSyncStatus.OK
    assert enabled.service_items is None


# ----------------------------------------------------------------------
# 2. Structured services (5)
# ----------------------------------------------------------------------
async def test_structured_service_type_id_resolved_to_display_name(db_session):
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    client.profile_by_resource["locations/67890"] = _profile(
        "locations/67890",
        serviceItems=[{"structuredServiceItem": {"serviceTypeId": "haircut"}}],
    )
    client.categories_by_name["categories/gcid:hair_salon"] = {
        "name": "categories/gcid:hair_salon",
        "serviceTypes": [{"serviceTypeId": "haircut", "displayName": "Haircut"}],
    }

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    assert enabled.service_items == [
        {
            "kind": "structured",
            "service_type_id": "haircut",
            "display_name": "Haircut",
            "resolved": True,
        }
    ]


async def test_unresolvable_structured_service_type_id_is_retained_but_marked_unresolved(db_session):
    """No category resolves it (either the id genuinely isn't in any of
    the location's categories, or resolution came back empty) — the item
    is KEPT with its raw id, `resolved: False`, `display_name: None`.
    Never a fabricated name."""
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    client.profile_by_resource["locations/67890"] = _profile(
        "locations/67890",
        serviceItems=[{"structuredServiceItem": {"serviceTypeId": "some-unknown-service-type"}}],
    )
    # No matching entry in categories_by_name -> resolution comes back empty.

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    assert enabled.service_items == [
        {
            "kind": "structured",
            "service_type_id": "some-unknown-service-type",
            "display_name": None,
            "resolved": False,
        }
    ]


async def test_structured_service_item_missing_service_type_id_is_skipped_not_fatal(db_session):
    """`serviceTypeId` is "Required" per Google's schema but a malformed
    response might omit it — the single bad item is dropped, the rest of
    the sync (and any other service items) proceeds normally."""
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    client.profile_by_resource["locations/67890"] = _profile(
        "locations/67890",
        serviceItems=[
            {"structuredServiceItem": {}},
            {"structuredServiceItem": {"serviceTypeId": "haircut"}},
        ],
    )
    client.categories_by_name["categories/gcid:hair_salon"] = {
        "serviceTypes": [{"serviceTypeId": "haircut", "displayName": "Haircut"}]
    }

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    assert enabled.profile_sync_status == GmbProfileSyncStatus.OK
    assert len(enabled.service_items) == 1
    assert enabled.service_items[0]["service_type_id"] == "haircut"


async def test_structured_service_description_captured_when_present(db_session):
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    client.profile_by_resource["locations/67890"] = _profile(
        "locations/67890",
        serviceItems=[
            {"structuredServiceItem": {"serviceTypeId": "haircut", "description": "A classic cut and style."}}
        ],
    )

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    assert enabled.service_items[0]["description"] == "A classic cut and style."


async def test_structured_service_price_is_never_persisted(db_session):
    """Explicit GMB-10B-1 requirement: `price` exists on Google's schema
    but must not be stored — no current consumer needs it."""
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    client.profile_by_resource["locations/67890"] = _profile(
        "locations/67890",
        serviceItems=[
            {
                "price": {"currencyCode": "USD", "units": "25"},
                "structuredServiceItem": {"serviceTypeId": "haircut"},
            }
        ],
    )

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    assert "price" not in enabled.service_items[0]


# ----------------------------------------------------------------------
# 3. Free-form services (4)
# ----------------------------------------------------------------------
async def test_free_form_service_captures_category_and_display_name(db_session):
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    client.profile_by_resource["locations/67890"] = _profile(
        "locations/67890",
        serviceItems=[
            {"freeFormServiceItem": {"category": "categories/gcid:hair_salon", "label": {"displayName": "Beard Trim"}}}
        ],
    )

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    assert enabled.service_items == [
        {"kind": "free_form", "category": "categories/gcid:hair_salon", "display_name": "Beard Trim"}
    ]


async def test_free_form_service_captures_optional_description_and_language_code(db_session):
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    client.profile_by_resource["locations/67890"] = _profile(
        "locations/67890",
        serviceItems=[
            {
                "freeFormServiceItem": {
                    "category": "categories/gcid:hair_salon",
                    "label": {
                        "displayName": "Beard Trim",
                        "description": "Straight-razor beard shaping.",
                        "languageCode": "en",
                    },
                }
            }
        ],
    )

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    item = enabled.service_items[0]
    assert item["description"] == "Straight-razor beard shaping."
    assert item["language_code"] == "en"


async def test_free_form_service_missing_or_empty_display_name_is_skipped(db_session):
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    client.profile_by_resource["locations/67890"] = _profile(
        "locations/67890",
        serviceItems=[
            {"freeFormServiceItem": {"category": "categories/gcid:hair_salon", "label": {"displayName": ""}}},
            {"freeFormServiceItem": {"category": "categories/gcid:hair_salon", "label": {}}},
            {"freeFormServiceItem": {"category": "categories/gcid:hair_salon", "label": {"displayName": "Beard Trim"}}},
        ],
    )

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    assert len(enabled.service_items) == 1
    assert enabled.service_items[0]["display_name"] == "Beard Trim"


async def test_free_form_label_normalization_touches_whitespace_only_never_wording_or_casing(db_session):
    """Explicit requirement: `label.displayName` is canonical — normalize
    ONLY whitespace/control characters, never casing or wording."""
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    client.profile_by_resource["locations/67890"] = _profile(
        "locations/67890",
        serviceItems=[
            {
                "freeFormServiceItem": {
                    "category": "categories/gcid:hair_salon",
                    "label": {"displayName": "  Hair   Colour \x07 "},
                }
            }
        ],
    )

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    # Whitespace collapsed/trimmed and the stray control char stripped —
    # but "Colour" is NOT changed to "Color", casing is untouched.
    assert enabled.service_items[0]["display_name"] == "Hair Colour"


# ----------------------------------------------------------------------
# 4. Multiple services (4)
# ----------------------------------------------------------------------
async def test_multiple_structured_and_free_form_items_all_preserved(db_session):
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    client.profile_by_resource["locations/67890"] = _profile(
        "locations/67890",
        serviceItems=[
            {"structuredServiceItem": {"serviceTypeId": "haircut"}},
            {"structuredServiceItem": {"serviceTypeId": "shave"}},
            {"freeFormServiceItem": {"category": "categories/gcid:hair_salon", "label": {"displayName": "Beard Trim"}}},
        ],
    )
    client.categories_by_name["categories/gcid:hair_salon"] = {
        "serviceTypes": [
            {"serviceTypeId": "haircut", "displayName": "Haircut"},
            {"serviceTypeId": "shave", "displayName": "Shave"},
        ]
    }

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    assert len(enabled.service_items) == 3
    kinds = {item["kind"] for item in enabled.service_items}
    assert kinds == {"structured", "free_form"}


async def test_exact_duplicate_free_form_items_are_deduplicated(db_session):
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    client.profile_by_resource["locations/67890"] = _profile(
        "locations/67890",
        serviceItems=[
            {"freeFormServiceItem": {"category": "categories/gcid:hair_salon", "label": {"displayName": "Beard Trim"}}},
            {"freeFormServiceItem": {"category": "categories/gcid:hair_salon", "label": {"displayName": "Beard Trim"}}},
        ],
    )

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    assert len(enabled.service_items) == 1


async def test_differently_worded_free_form_services_are_never_merged(db_session):
    """Explicit product requirement: "Hair Colour" and "Hair Coloring"
    are NOT necessarily the same service and must both be preserved —
    dedup is exact-label only, never semantic."""
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    client.profile_by_resource["locations/67890"] = _profile(
        "locations/67890",
        serviceItems=[
            {"freeFormServiceItem": {"category": "categories/gcid:hair_salon", "label": {"displayName": "Hair Colour"}}},
            {"freeFormServiceItem": {"category": "categories/gcid:hair_salon", "label": {"displayName": "Hair Coloring"}}},
        ],
    )

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    display_names = {item["display_name"] for item in enabled.service_items}
    assert display_names == {"Hair Colour", "Hair Coloring"}


async def test_duplicate_structured_items_by_service_type_id_are_deduplicated(db_session):
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    client.profile_by_resource["locations/67890"] = _profile(
        "locations/67890",
        serviceItems=[
            {"structuredServiceItem": {"serviceTypeId": "haircut"}},
            {"structuredServiceItem": {"serviceTypeId": "haircut"}},
        ],
    )
    client.categories_by_name["categories/gcid:hair_salon"] = {
        "serviceTypes": [{"serviceTypeId": "haircut", "displayName": "Haircut"}]
    }

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    assert len(enabled.service_items) == 1


# ----------------------------------------------------------------------
# 5. Location isolation (2)
# ----------------------------------------------------------------------
async def test_two_locations_service_items_are_independent(db_session):
    client = FakeGoogleBusinessProfileClient(
        locations_by_account={
            "accounts/12345": [
                {"name": "accounts/12345/locations/aaa", "title": "Location A", "metadata": {}},
                {"name": "accounts/12345/locations/bbb", "title": "Location B", "metadata": {}},
            ]
        },
        profile_by_resource={
            "locations/aaa": _profile(
                "locations/aaa", serviceItems=[{"structuredServiceItem": {"serviceTypeId": "haircut"}}]
            ),
            "locations/bbb": _profile(
                "locations/bbb", serviceItems=[{"structuredServiceItem": {"serviceTypeId": "manicure"}}]
            ),
        },
    )
    user_id = uuid.uuid4()
    account, oauth_service = await _connected_account(db_session, client, user_id)
    service = _make_location_service(db_session, client, oauth_service)
    locations = await service.discover_locations(user_id=user_id, account_id=account.id)
    loc_a = next(loc for loc in locations if loc.google_location_resource.endswith("aaa"))
    loc_b = next(loc for loc in locations if loc.google_location_resource.endswith("bbb"))

    enabled_a = await service.enable_location(user_id=user_id, location_id=loc_a.id)
    enabled_b = await service.enable_location(user_id=user_id, location_id=loc_b.id)

    assert enabled_a.service_items[0]["service_type_id"] == "haircut"
    assert enabled_b.service_items[0]["service_type_id"] == "manicure"
    assert enabled_a.service_items != enabled_b.service_items


async def test_category_resolution_for_one_location_does_not_leak_into_another(db_session):
    """`categories.batchGet` is scoped per-location (that location's OWN
    categories) — a category id only Location B has must never resolve a
    structured item on Location A."""
    client = FakeGoogleBusinessProfileClient(
        locations_by_account={
            "accounts/12345": [
                {"name": "accounts/12345/locations/aaa", "title": "Location A", "metadata": {}},
                {"name": "accounts/12345/locations/bbb", "title": "Location B", "metadata": {}},
            ]
        },
        profile_by_resource={
            "locations/aaa": _profile(
                "locations/aaa",
                categories={"primaryCategory": {"name": "categories/gcid:hair_salon", "displayName": "Hair Salon"}},
                serviceItems=[{"structuredServiceItem": {"serviceTypeId": "haircut"}}],
            ),
            "locations/bbb": _profile(
                "locations/bbb",
                categories={"primaryCategory": {"name": "categories/gcid:nail_salon", "displayName": "Nail Salon"}},
                serviceItems=[{"structuredServiceItem": {"serviceTypeId": "haircut"}}],
            ),
        },
        categories_by_name={
            # Only Location B's category resolves "haircut" — Location A's
            # own category (hair_salon) does NOT.
            "categories/gcid:nail_salon": {"serviceTypes": [{"serviceTypeId": "haircut", "displayName": "Haircut"}]},
        },
    )
    user_id = uuid.uuid4()
    account, oauth_service = await _connected_account(db_session, client, user_id)
    service = _make_location_service(db_session, client, oauth_service)
    locations = await service.discover_locations(user_id=user_id, account_id=account.id)
    loc_a = next(loc for loc in locations if loc.google_location_resource.endswith("aaa"))
    loc_b = next(loc for loc in locations if loc.google_location_resource.endswith("bbb"))

    enabled_a = await service.enable_location(user_id=user_id, location_id=loc_a.id)
    enabled_b = await service.enable_location(user_id=user_id, location_id=loc_b.id)

    assert enabled_a.service_items[0]["resolved"] is False
    assert enabled_b.service_items[0]["resolved"] is True


# ----------------------------------------------------------------------
# 6. Refresh (4)
# ----------------------------------------------------------------------
async def test_initial_enable_populates_service_items(db_session):
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    assert location.service_items is None
    client.profile_by_resource["locations/67890"] = _profile(
        "locations/67890", serviceItems=[{"structuredServiceItem": {"serviceTypeId": "haircut"}}]
    )

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    assert enabled.service_items is not None


async def test_re_sync_replaces_service_items_with_latest_google_state(db_session):
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    client.profile_by_resource["locations/67890"] = _profile(
        "locations/67890", serviceItems=[{"structuredServiceItem": {"serviceTypeId": "haircut"}}]
    )
    await service.enable_location(user_id=user_id, location_id=location.id)

    # Business owner removed "haircut" and added a free-form service on Google.
    client.profile_by_resource["locations/67890"] = _profile(
        "locations/67890",
        serviceItems=[
            {"freeFormServiceItem": {"category": "categories/gcid:hair_salon", "label": {"displayName": "Beard Trim"}}}
        ],
    )
    resynced = await service.enable_location(user_id=user_id, location_id=location.id)

    assert len(resynced.service_items) == 1
    assert resynced.service_items[0]["kind"] == "free_form"


async def test_service_items_cleared_to_empty_list_when_google_reports_zero_services(db_session):
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    client.profile_by_resource["locations/67890"] = _profile(
        "locations/67890", serviceItems=[{"structuredServiceItem": {"serviceTypeId": "haircut"}}]
    )
    await service.enable_location(user_id=user_id, location_id=location.id)

    client.profile_by_resource["locations/67890"] = _profile("locations/67890", serviceItems=[])
    resynced = await service.enable_location(user_id=user_id, location_id=location.id)

    assert resynced.service_items == []


async def test_failed_resync_does_not_touch_previously_synced_service_items(db_session, monkeypatch):
    """Mirrors the existing all-or-nothing `_sync_profile` failure
    contract: a failed `locations.get` must leave stale-but-valid data
    (including `service_items`) completely untouched."""
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    client.profile_by_resource["locations/67890"] = _profile(
        "locations/67890", serviceItems=[{"structuredServiceItem": {"serviceTypeId": "haircut"}}]
    )
    enabled = await service.enable_location(user_id=user_id, location_id=location.id)
    original_items = enabled.service_items

    from sendlo_shared.exceptions import ExternalServiceException

    async def _boom(*args, **kwargs):
        raise ExternalServiceException("Google is down")

    monkeypatch.setattr(client, "get_location", _boom)
    resynced = await service.enable_location(user_id=user_id, location_id=location.id)

    assert resynced.profile_sync_status == GmbProfileSyncStatus.FAILED
    assert resynced.service_items == original_items


# ----------------------------------------------------------------------
# 7. Performance (2)
# ----------------------------------------------------------------------
async def test_category_resolution_makes_exactly_one_call_regardless_of_service_item_count(db_session):
    """N+1 proof: 10 structured service items sharing the SAME category
    must still result in exactly ONE `categories.batchGet` call — never
    one call per service item."""
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    client.profile_by_resource["locations/67890"] = _profile(
        "locations/67890",
        serviceItems=[
            {"structuredServiceItem": {"serviceTypeId": f"service-{i}"}} for i in range(10)
        ],
    )
    client.categories_by_name["categories/gcid:hair_salon"] = {
        "serviceTypes": [{"serviceTypeId": f"service-{i}", "displayName": f"Service {i}"} for i in range(10)]
    }

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    assert client.get_categories_calls == 1
    assert len(enabled.service_items) == 10
    assert all(item["resolved"] for item in enabled.service_items)


async def test_no_categories_batchget_call_when_location_has_no_categories(db_session):
    """Empty-input short-circuit: a location with no categories at all
    (or no structured service items) triggers zero `categories.batchGet`
    calls, matching the established no-op-on-empty-input convention."""
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    client.profile_by_resource["locations/67890"] = _profile("locations/67890", categories=None)

    await service.enable_location(user_id=user_id, location_id=location.id)

    assert client.get_categories_calls == 0


# ----------------------------------------------------------------------
# 8. Regression (6)
# ----------------------------------------------------------------------
async def test_existing_profile_fields_unaffected_by_service_items_sync(db_session):
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    client.profile_by_resource["locations/67890"] = _profile(
        "locations/67890", serviceItems=[{"structuredServiceItem": {"serviceTypeId": "haircut"}}]
    )

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    assert enabled.display_name == "Fake Location"
    assert enabled.address == "123 Main St, Faketown"
    assert enabled.business_status == "OPEN"
    assert enabled.place_id == "ChIJfake12345"


async def test_discovery_read_mask_is_unaffected_by_service_items():
    """`list_locations`' own (separate, minimal) readMask must remain
    exactly what it was — GMB-10B-1 only touches `get_location`'s
    `_PROFILE_READ_MASK`, never discovery's."""
    import httpx
    import respx

    from app.core.config import Settings
    from app.services.google_client import GoogleBusinessProfileClient

    base = "https://mybusinessbusinessinformation.googleapis.com/v1"
    settings = Settings(GMB_BUSINESS_INFORMATION_BASE_URL=base)
    client = GoogleBusinessProfileClient(settings)
    with respx.mock:
        route = respx.get(f"{base}/accounts/12345/locations").mock(
            return_value=httpx.Response(200, json={"locations": []})
        )
        await client.list_locations(access_token="tok", account_resource="accounts/12345")
        sent_url = str(route.calls.last.request.url)
        assert "serviceItems" not in sent_url
        assert "readMask=name" in sent_url.replace("%2C", ",")
    await client.close()


async def test_category_resolution_failure_does_not_fail_the_whole_profile_sync(db_session):
    """`categories.batchGet` itself raising must not fail `_sync_profile`
    — every structured item is simply marked unresolved instead."""
    from sendlo_shared.exceptions import ExternalServiceException

    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    client.profile_by_resource["locations/67890"] = _profile(
        "locations/67890", serviceItems=[{"structuredServiceItem": {"serviceTypeId": "haircut"}}]
    )
    client.get_categories_should_raise = ExternalServiceException("Google categories API is down")

    enabled = await service.enable_location(user_id=user_id, location_id=location.id)

    assert enabled.profile_sync_status == GmbProfileSyncStatus.OK
    assert enabled.service_items[0]["resolved"] is False


async def test_service_items_are_cleared_on_content_retention_expiry(db_session):
    """`service_items` is a Content field — the existing 30-day retention
    sweep must clear it exactly like every other Google-Content field
    (no partial retention under a different name)."""
    from datetime import datetime, timedelta, timezone

    from app.repositories.gmb_location_repository import GmbLocationRepository

    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    service, location = await _discover_one_location(db_session, client, user_id)
    client.profile_by_resource["locations/67890"] = _profile(
        "locations/67890", serviceItems=[{"structuredServiceItem": {"serviceTypeId": "haircut"}}]
    )
    enabled = await service.enable_location(user_id=user_id, location_id=location.id)
    assert enabled.service_items is not None

    repo = GmbLocationRepository(db_session)
    enabled.google_content_expires_at = datetime.now(timezone.utc) - timedelta(days=1)
    cleared = await repo._apply_content_expiry(enabled, now=datetime.now(timezone.utc))

    assert cleared is True
    assert enabled.service_items is None


async def test_discover_locations_still_never_writes_service_items(db_session):
    """Discovery's `upsert()` (a different readMask/call than profile
    sync) must not be affected — `service_items` stays `None` on a
    freshly-discovered, not-yet-enabled location."""
    client = FakeGoogleBusinessProfileClient()
    user_id = uuid.uuid4()
    account, oauth_service = await _connected_account(db_session, client, user_id)
    service = _make_location_service(db_session, client, oauth_service)

    locations = await service.discover_locations(user_id=user_id, account_id=account.id)

    assert locations[0].service_items is None


async def test_manual_topic_field_behavior_is_unaffected_by_service_items_sync(db_session):
    """GMB-10B-1 explicitly does not touch post generation — confirms
    `GmbPostGenerateRequest`'s manual `topic` field still works exactly
    as before, independent of whether `service_items` is populated."""
    from app.models.enums import GmbPostType
    from app.schemas.post import GmbPostGenerateRequest

    payload = GmbPostGenerateRequest(post_type=GmbPostType.UPDATE, topic="Weekend hair styling special")
    assert payload.topic == "Weekend hair styling special"

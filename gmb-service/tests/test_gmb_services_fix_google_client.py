"""GMB-AUTOFIX P3.1: the services (`serviceItems`) read and write on `GoogleBusinessProfileClient`, and the
interpretation of that read (`app.services.fix.service_items.read_state`).

Isolated: the real client against a mocked HTTP transport (`respx`, every request must match a mocked route) and a
base URL under the reserved `.invalid` domain, so nothing can reach Google even by mistake. No database.
"""

from __future__ import annotations

import ast
import copy
import inspect
import json
from pathlib import Path

import httpx
import pytest
import respx

from app.core.config import Settings
from app.services.fix.kinds import MalformedRead
from app.services.fix.service_items import Editability, read_state
from app.services.google_client import (
    GoogleAuthExpiredError,
    GoogleBusinessProfileClient,
    GoogleInvalidRequestError,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
)
from sendlo_shared.exceptions import ExternalServiceException

_BASE = "https://gbp-business-information.invalid/v1"
_URL = f"{_BASE}/locations/67890"
APP = Path(__file__).resolve().parents[1] / "app"

# A realistic existing list: a structured item with a price, a free-form item, and a field Sendlo does not know.
EXISTING = [
    {"structuredServiceItem": {"serviceTypeId": "job_type_id:drain_cleaning", "description": "Same-day drains."},
     "price": {"currencyCode": "INR", "units": "1500"}},
    {"freeFormServiceItem": {"category": "categories/gcid:plumber",
                             "label": {"displayName": "Boiler checks", "description": "Annual check.",
                                       "languageCode": "en"}}},
    {"structuredServiceItem": {"serviceTypeId": "job_type_id:leak_repair"}, "futureGoogleField": {"x": [1, 2]}},
]


def _client() -> GoogleBusinessProfileClient:
    return GoogleBusinessProfileClient(Settings(GMB_BUSINESS_INFORMATION_BASE_URL=_BASE))


def _location(**over) -> dict:
    raw = {
        "name": "locations/67890",
        "languageCode": "en",
        "categories": {"primaryCategory": {"name": "categories/gcid:plumber", "displayName": "Plumber"},
                       "additionalCategories": [{"name": "categories/gcid:heating_contractor"}]},
        "serviceItems": copy.deepcopy(EXISTING),
        "metadata": {"canModifyServiceList": True, "hasPendingEdits": False},
    }
    raw.update(over)
    return raw


# ======================================================================================= the client: read
@respx.mock
@pytest.mark.asyncio
async def test_services_read_uses_its_own_fixed_mask_and_returns_the_body():
    route = respx.get(_URL).mock(return_value=httpx.Response(200, json=_location()))
    out = await _client().get_location_services(access_token="tok", location_resource="locations/67890")
    req = route.calls.last.request
    assert req.method == "GET"
    assert dict(req.url.params) == {"readMask": "name,languageCode,categories,serviceItems,metadata"}
    assert req.headers["Authorization"] == "Bearer tok"
    assert out["serviceItems"] == EXISTING


def test_services_read_mask_is_separate_from_the_other_masks():
    c = GoogleBusinessProfileClient
    assert c._SERVICES_FIX_READ_MASK == "name,languageCode,categories,serviceItems,metadata"
    # P2's description read and the audit / sync reads are untouched by P3.1.
    assert c._FIX_READ_MASK == "name,title,languageCode,categories,storefrontAddress,serviceArea,profile,metadata"
    assert c.DESCRIPTION_UPDATE_MASK == "profile.description"


@pytest.mark.parametrize("resource", ["accounts/1/locations/2", "locations/", "", "locations/1?x=1", "locations/1/x"])
@pytest.mark.asyncio
async def test_services_read_refuses_anything_but_a_bare_location(resource):
    # A router of its own (`assert_all_called=False`): the catch-all route must not leak into other tests.
    with respx.mock(assert_all_called=False) as router:
        route = router.get(url__startswith=_BASE).mock(return_value=httpx.Response(200, json={}))
        with pytest.raises(ValueError):
            await _client().get_location_services(access_token="t", location_resource=resource)
        assert not route.called


# ======================================================================================= the client: write
@respx.mock
@pytest.mark.parametrize("validate_only, params", [
    (True, {"updateMask": "serviceItems", "validateOnly": "true"}),
    (False, {"updateMask": "serviceItems"}),
])
@pytest.mark.asyncio
async def test_services_write_sends_only_the_services_mask_and_the_list_verbatim(validate_only, params):
    route = respx.patch(_URL).mock(return_value=httpx.Response(200, json={} if validate_only else _location()))
    items = copy.deepcopy(EXISTING) + [{"structuredServiceItem": {"serviceTypeId": "job_type_id:new_one"}}]
    await _client().patch_location_service_items(access_token="tok", location_resource="locations/67890",
                                                 service_items=items, validate_only=validate_only)
    req = route.calls.last.request
    assert req.method == "PATCH" and dict(req.url.params) == params
    assert req.headers["Authorization"] == "Bearer tok"
    # Exactly the list given: same order, prices and the unknown field kept, nothing added or normalised.
    assert json.loads(req.content) == {"serviceItems": items}


@respx.mock
@pytest.mark.asyncio
async def test_a_dry_run_with_no_errors_returns_googles_empty_answer():
    respx.patch(_URL).mock(return_value=httpx.Response(200, json={}))
    out = await _client().patch_location_service_items(access_token="t", location_resource="locations/67890",
                                                       service_items=copy.deepcopy(EXISTING), validate_only=True)
    assert out in ({}, None)


@pytest.mark.parametrize("items", [[], None, "x", {"serviceItems": []}, [EXISTING[0], "not-an-object"], [None]])
@pytest.mark.asyncio
async def test_services_write_refuses_an_empty_or_malformed_list_and_sends_nothing(items):
    with respx.mock(assert_all_called=False) as router:
        route = router.patch(url__startswith=_BASE).mock(return_value=httpx.Response(200, json={}))
        for validate_only in (True, False):
            with pytest.raises(ValueError):
                await _client().patch_location_service_items(access_token="t", location_resource="locations/67890",
                                                             service_items=items, validate_only=validate_only)
        assert not route.called  # in particular: an empty list, which would remove every service, is never sent


@pytest.mark.parametrize("resource", ["accounts/1/locations/2", "locations/", "", "locations/1?x=1", "locations/1/x"])
@pytest.mark.asyncio
async def test_services_write_refuses_anything_but_a_bare_location(resource):
    with respx.mock(assert_all_called=False) as router:
        route = router.patch(url__startswith=_BASE).mock(return_value=httpx.Response(200, json={}))
        with pytest.raises(ValueError):
            await _client().patch_location_service_items(access_token="t", location_resource=resource,
                                                         service_items=copy.deepcopy(EXISTING), validate_only=True)
        assert not route.called


@respx.mock
@pytest.mark.parametrize("status,body,exc", [
    (400, {"error": {"status": "INVALID_ARGUMENT", "details": [{"fieldViolations": [{"field": "service_items"}]}]}},
     GoogleInvalidRequestError),
    (401, {"error": {"status": "UNAUTHENTICATED"}}, GoogleAuthExpiredError),
    (403, {"error": {"status": "PERMISSION_DENIED"}}, GooglePermissionDeniedError),
    (404, {"error": {"status": "NOT_FOUND"}}, GoogleResourceNotFoundError),
    (429, {"error": {"status": "RESOURCE_EXHAUSTED"}}, GoogleRateLimitedError),
    (500, {"error": {"status": "INTERNAL"}}, ExternalServiceException),
    (503, {"error": {"status": "UNAVAILABLE"}}, ExternalServiceException),
])
@pytest.mark.asyncio
async def test_services_write_errors_follow_the_p2_contract(status, body, exc):
    respx.patch(_URL).mock(return_value=httpx.Response(status, json=body, headers={"Retry-After": "30"}))
    with pytest.raises(exc) as raised:
        await _client().patch_location_service_items(access_token="t", location_resource="locations/67890",
                                                     service_items=copy.deepcopy(EXISTING), validate_only=False)
    if exc is GoogleRateLimitedError:
        assert raised.value.retry_after_seconds == 30
    if exc is GoogleInvalidRequestError:
        assert raised.value.status_code == 400  # definitive: Google changed nothing
    if exc is ExternalServiceException:
        assert type(raised.value) is ExternalServiceException  # ambiguous: Google may have replaced the list


@respx.mock
@pytest.mark.asyncio
async def test_a_timeout_on_the_services_write_is_ambiguous():
    respx.patch(_URL).mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(ExternalServiceException) as raised:
        await _client().patch_location_service_items(access_token="t", location_resource="locations/67890",
                                                     service_items=copy.deepcopy(EXISTING), validate_only=False)
    assert type(raised.value) is ExternalServiceException


def test_there_is_still_no_generic_field_patch():
    c = GoogleBusinessProfileClient
    assert c.SERVICE_ITEMS_UPDATE_MASK == "serviceItems"
    assert set(inspect.signature(c.patch_location_service_items).parameters) == {
        "self", "access_token", "location_resource", "service_items", "validate_only"}
    # P2's write is unchanged.
    assert set(inspect.signature(c.patch_location_description).parameters) == {
        "self", "access_token", "location_resource", "description", "validate_only"}


def _called(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}


def test_only_the_services_fix_kind_calls_the_services_write():
    """Since P3.6 the one caller is the SERVICE_ITEMS fix kind (run by the fix worker's executor); nothing else in
    the app — no route, no other worker — can write services to Google."""
    callers = [p for p in APP.rglob("*.py") if p != APP / "services" / "google_client.py"
               and "patch_location_service_items" in _called(p)]
    assert callers == [APP / "services" / "fix" / "service_kind.py"]


# ======================================================================================= interpreting the read
def test_existing_services_are_kept_exactly_in_order_with_every_field():
    raw = _location()
    state = read_state(raw)
    assert list(state.items) == EXISTING  # order, prices, descriptions, the unknown field
    assert state.items[0]["price"] == {"currencyCode": "INR", "units": "1500"}
    assert state.items[2]["futureGoogleField"] == {"x": [1, 2]}


def test_the_read_state_is_a_deep_copy_of_googles_answer():
    raw = _location()
    state = read_state(raw)
    state.items[0]["price"]["units"] = "1"
    raw["serviceItems"][1]["freeFormServiceItem"]["label"]["displayName"] = "changed"
    assert read_state(_location()).items == tuple(EXISTING)
    assert state.items[1]["freeFormServiceItem"]["label"]["displayName"] == "Boiler checks"


@pytest.mark.parametrize("value", ["absent", None, []])
def test_no_services_is_an_empty_list(value):
    raw = _location()
    if value == "absent":
        raw.pop("serviceItems")
    else:
        raw["serviceItems"] = value
    assert read_state(raw).items == ()


@pytest.mark.parametrize("raw", [
    None, [], "x", {}, {"name": ""},
    {"name": "locations/1", "serviceItems": "x"},
    {"name": "locations/1", "serviceItems": {"structuredServiceItem": {}}},
    {"name": "locations/1", "serviceItems": [EXISTING[0], "x"]},
    {"name": "locations/1", "serviceItems": [None]},
    {"name": "locations/1", "metadata": "x"},
    {"name": "locations/1", "categories": "x"},
    {"name": "locations/1", "categories": {"additionalCategories": "x"}},
])
def test_a_malformed_read_is_never_interpreted(raw):
    with pytest.raises(MalformedRead):
        read_state(raw)


@pytest.mark.parametrize("metadata, expected", [
    ({"canModifyServiceList": True}, Editability.EDITABLE),
    ({"canModifyServiceList": False}, Editability.NOT_EDITABLE),
    ({}, Editability.UNKNOWN),  # not reported -> never assumed editable
    ({"canModifyServiceList": None}, Editability.UNKNOWN),
    ({"canModifyServiceList": "true"}, Editability.UNKNOWN),  # only a real boolean counts
    ({"canModifyServiceList": 1}, Editability.UNKNOWN),
])
def test_editability_comes_only_from_can_modify_service_list(metadata, expected):
    assert read_state(_location(metadata=metadata)).editability is expected


def test_missing_metadata_is_unknown_editability():
    raw = _location()
    raw.pop("metadata")
    assert read_state(raw).editability is Editability.UNKNOWN


def test_pending_edits_language_and_categories_are_reported():
    state = read_state(_location(metadata={"canModifyServiceList": True, "hasPendingEdits": True}))
    assert state.pending is True and state.language_code == "en"
    assert state.primary_category == "categories/gcid:plumber"
    assert state.category_names == ("categories/gcid:plumber", "categories/gcid:heating_contractor")


def test_categories_without_names_are_ignored_not_invented():
    state = read_state(_location(categories={"additionalCategories": [{"displayName": "No id"}, {"name": ""}]},
                                 languageCode=""))
    assert state.primary_category is None and state.category_names == () and state.language_code is None

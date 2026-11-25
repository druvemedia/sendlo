"""GMB-AUTOFIX P3.2: the services read-modify-write merge, the full-list fingerprint and the pre-write check
(`app.services.fix.service_merge`).

Pure functions plus a recording fake Google client — no database, no network, never real Google.
"""

from __future__ import annotations

import copy
import json
import re

import pytest

from app.services.fix.kinds import MalformedRead
from app.services.fix.service_items import read_state
from app.services.fix.service_merge import (
    MAX_NEW_SERVICES,
    DescriptionFill,
    MergeRejected,
    NewCatalogueService,
    NewCustomService,
    Refusal,
    ServicesChange,
    WriteRefused,
    baseline,
    merge,
    prepare_write,
    read_and_prepare,
    services_fingerprint,
)

PLUMBER, HEATING = "categories/gcid:plumber", "categories/gcid:heating_contractor"

EXISTING = [
    # 0: structured, priced, described
    {"structuredServiceItem": {"serviceTypeId": "job_type_id:drain_cleaning", "description": "Same-day drains."},
     "price": {"currencyCode": "INR", "units": "1500", "nanos": 500000000}},
    # 1: free-form, described
    {"freeFormServiceItem": {"category": PLUMBER,
                             "label": {"displayName": "Boiler checks", "description": "Annual check.",
                                       "languageCode": "en"}}},
    # 2: structured, NO description, carrying a field Sendlo does not know
    {"structuredServiceItem": {"serviceTypeId": "job_type_id:leak_repair"}, "futureGoogleField": {"x": [1, 2]}},
    # 3: free-form, NO description, under the additional category, with a price
    {"freeFormServiceItem": {"category": HEATING, "label": {"displayName": "Radiator bleeding", "languageCode": "en"}},
     "price": {"currencyCode": "INR", "units": "300"}},
    # 4: an item Sendlo can't interpret (neither kind) — must still be sent back untouched
    {"someNewServiceKind": {"id": "z"}},
]


def _raw(items=None, **over) -> dict:
    raw = {
        "name": "locations/67890",
        "languageCode": "en",
        "categories": {"primaryCategory": {"name": PLUMBER}, "additionalCategories": [{"name": HEATING}]},
        "serviceItems": copy.deepcopy(EXISTING if items is None else items),
        "metadata": {"canModifyServiceList": True, "hasPendingEdits": False},
    }
    raw.update(over)
    return raw


def _state(items=None, **over):
    return read_state(_raw(items, **over))


CHANGE = ServicesChange(
    additions=(NewCatalogueService("job_type_id:water_heater_install", "Installs and replaces water heaters."),
               NewCustomService(PLUMBER, "Emergency call-outs", "Out-of-hours visits.")),
    fills=(DescriptionFill(2, "Finds and fixes leaks."), DescriptionFill(3, "Releases trapped air.")),
)


# ======================================================================================= 1-5: preservation
def test_every_existing_service_is_kept_in_place_and_unchanged_apart_from_approved_fills():
    out = merge(_state(), CHANGE)
    assert len(out) == len(EXISTING) + 2
    for i in (0, 1, 4):
        assert out[i] == EXISTING[i]  # untouched items: exactly equal
    # Filled items: identical except the one description path.
    expected2 = copy.deepcopy(EXISTING[2])
    expected2["structuredServiceItem"]["description"] = "Finds and fixes leaks."
    expected3 = copy.deepcopy(EXISTING[3])
    expected3["freeFormServiceItem"]["label"]["description"] = "Releases trapped air."
    assert out[2] == expected2 and out[3] == expected3


def test_unknown_fields_and_unknown_item_kinds_are_preserved():
    out = merge(_state(), CHANGE)
    assert out[2]["futureGoogleField"] == {"x": [1, 2]}
    assert out[4] == {"someNewServiceKind": {"id": "z"}}


def test_prices_are_preserved_and_never_added():
    out = merge(_state(), CHANGE)
    assert out[0]["price"] == {"currencyCode": "INR", "units": "1500", "nanos": 500000000}
    assert out[3]["price"] == {"currencyCode": "INR", "units": "300"}
    assert all("price" not in item for item in out[len(EXISTING):])


def test_existing_descriptions_are_preserved():
    out = merge(_state(), CHANGE)
    assert out[0]["structuredServiceItem"]["description"] == "Same-day drains."
    assert out[1]["freeFormServiceItem"]["label"]["description"] == "Annual check."


def test_existing_order_is_kept_and_additions_are_appended_in_the_given_order():
    out = merge(_state(), CHANGE)
    # Position by position, each existing item is still where it was (identity by serviceTypeId / name / kind).
    def key(item):
        return (item.get("structuredServiceItem", {}).get("serviceTypeId")
                or item.get("freeFormServiceItem", {}).get("label", {}).get("displayName")
                or next(iter(item)))
    assert [key(i) for i in out[:len(EXISTING)]] == [key(i) for i in EXISTING]
    assert out[5]["structuredServiceItem"]["serviceTypeId"] == "job_type_id:water_heater_install"
    assert out[6]["freeFormServiceItem"]["label"]["displayName"] == "Emergency call-outs"


def test_merge_never_mutates_googles_read_or_the_change():
    raw = _raw()
    state = read_state(raw)
    snapshot_state, snapshot_change = copy.deepcopy(state.items), copy.deepcopy(CHANGE)
    out = merge(state, CHANGE)
    out[0]["price"]["units"] = "1"
    out[2]["structuredServiceItem"]["description"] = "tampered"
    assert state.items == snapshot_state and CHANGE == snapshot_change
    assert raw["serviceItems"] == EXISTING


# ======================================================================================= 6-7: additions
def test_catalogue_additions_have_the_structured_shape_only():
    out = merge(_state(), ServicesChange(additions=(NewCatalogueService("job_type_id:a"),
                                                    NewCatalogueService("job_type_id:b", "Described."))))
    assert out[-2:] == [{"structuredServiceItem": {"serviceTypeId": "job_type_id:a"}},
                        {"structuredServiceItem": {"serviceTypeId": "job_type_id:b", "description": "Described."}}]


def test_custom_additions_are_filed_under_the_owners_category_with_the_location_language():
    out = merge(_state(), ServicesChange(additions=(
        NewCustomService(HEATING, "Underfloor heating", "Installs underfloor heating."),
        NewCustomService(PLUMBER, "Tap fitting", language_code="hi"))))
    assert out[-2] == {"freeFormServiceItem": {"category": HEATING, "label": {
        "displayName": "Underfloor heating", "description": "Installs underfloor heating.", "languageCode": "en"}}}
    assert out[-1] == {"freeFormServiceItem": {"category": PLUMBER, "label": {
        "displayName": "Tap fitting", "languageCode": "hi"}}}


def test_a_custom_service_must_use_one_of_the_locations_categories():
    with pytest.raises(MergeRejected) as r:
        merge(_state(), ServicesChange(additions=(NewCustomService("categories/gcid:bakery", "Bread"),)))
    assert r.value.code == "addition_category_not_on_location"


@pytest.mark.parametrize("addition", [
    NewCatalogueService("job_type_id:drain_cleaning"),  # already on the profile
    NewCustomService(PLUMBER, "boiler   CHECKS"),  # same name as an existing custom service (normalised)
])
def test_an_addition_that_duplicates_an_existing_service_is_rejected(addition):
    with pytest.raises(MergeRejected) as r:
        merge(_state(), ServicesChange(additions=(addition,)))
    assert r.value.code == "addition_duplicate"


def test_two_identical_additions_are_rejected():
    with pytest.raises(MergeRejected):
        merge(_state(), ServicesChange(additions=(NewCatalogueService("job_type_id:x"),
                                                  NewCatalogueService("job_type_id:x"))))


# ======================================================================================= 8-9: description fills
@pytest.mark.parametrize("item, path", [
    ({"structuredServiceItem": {"serviceTypeId": "t"}}, ("structuredServiceItem", "description")),
    ({"structuredServiceItem": {"serviceTypeId": "t", "description": "   "}}, ("structuredServiceItem", "description")),
    ({"structuredServiceItem": {"serviceTypeId": "t", "description": ""}}, ("structuredServiceItem", "description")),
    ({"freeFormServiceItem": {"category": PLUMBER, "label": {"displayName": "N"}}},
     ("freeFormServiceItem", "label", "description")),
])
def test_a_missing_description_is_filled(item, path):
    out = merge(_state([item]), ServicesChange(fills=(DescriptionFill(0, "Now described."),)))
    node = out[0]
    for key in path:
        node = node[key]
    assert node == "Now described."


@pytest.mark.parametrize("index", [0, 1])  # a structured and a free-form service that already have descriptions
def test_an_existing_description_is_never_overwritten(index):
    with pytest.raises(MergeRejected) as r:
        merge(_state(), ServicesChange(fills=(DescriptionFill(index, "Replacement."),)))
    assert r.value.code == "fill_target_already_described"


def test_an_item_sendlo_cannot_interpret_is_never_filled():
    with pytest.raises(MergeRejected) as r:
        merge(_state(), ServicesChange(fills=(DescriptionFill(4, "x"),)))
    assert r.value.code == "fill_target_unrecognised"


def test_a_free_form_item_without_a_label_is_never_filled():
    with pytest.raises(MergeRejected):
        merge(_state([{"freeFormServiceItem": {"category": PLUMBER}}]), ServicesChange(fills=(DescriptionFill(0, "x"),)))


# ======================================================================================= 10: empty / malformed
@pytest.mark.parametrize("change, code", [
    (ServicesChange(), "change_empty"),
    ("not a change", "change_invalid"),
    (ServicesChange(fills=(DescriptionFill(99, "x"),)), "fill_index_invalid"),
    (ServicesChange(fills=(DescriptionFill(-1, "x"),)), "fill_index_invalid"),
    (ServicesChange(fills=(DescriptionFill(True, "x"),)), "fill_invalid"),  # a bool is not an index
    (ServicesChange(fills=(DescriptionFill(2, "a"), DescriptionFill(2, "b"))), "fill_index_invalid"),
    (ServicesChange(fills=(DescriptionFill(2, ""),)), "fill_description_invalid"),
    (ServicesChange(fills=(DescriptionFill(2, " padded "),)), "fill_description_invalid"),  # never trimmed silently
    (ServicesChange(fills=(DescriptionFill(2, None),)), "fill_description_invalid"),
    (ServicesChange(additions=(NewCatalogueService(""),)), "addition_service_type_invalid"),
    (ServicesChange(additions=(NewCatalogueService("t", ""),)), "addition_description_invalid"),
    (ServicesChange(additions=(NewCustomService(PLUMBER, "  "),)), "addition_name_invalid"),
    (ServicesChange(additions=(NewCustomService(PLUMBER, "Name", language_code=""),)), "addition_language_invalid"),
    (ServicesChange(additions=(NewCustomService("", "Name"),)), "addition_category_invalid"),
    (ServicesChange(additions=({"structuredServiceItem": {"serviceTypeId": "raw"}},)), "addition_type_invalid"),
])
def test_empty_or_malformed_changes_are_rejected(change, code):
    with pytest.raises(MergeRejected) as r:
        merge(_state(), change)
    assert r.value.code == code


def test_the_merged_list_is_never_empty():
    out = merge(_state([]), ServicesChange(additions=(NewCatalogueService("job_type_id:first"),)))
    assert out == [{"structuredServiceItem": {"serviceTypeId": "job_type_id:first"}}]
    with pytest.raises(MergeRejected):
        merge(_state([]), ServicesChange())


@pytest.mark.parametrize("tamper", ["drop", "reorder", "alter_price", "alter_description", "alter_unknown",
                                    "extra", "fill_elsewhere"])
def test_the_merge_self_check_rejects_any_tampered_result(tamper):
    """`_verify` is the merge's independent re-check of its own output (defence in depth): fed a result that
    differs from "existing items unchanged + approved fills + approved additions", it must refuse."""
    from app.services.fix.service_merge import _verify

    fills = (DescriptionFill(2, "Finds and fixes leaks."),)
    good = merge(_state(), ServicesChange(fills=fills))
    _verify(copy.deepcopy(EXISTING), copy.deepcopy(good), fills, 0)  # the real output passes
    bad = copy.deepcopy(good)
    if tamper == "drop":
        bad.pop(1)
    elif tamper == "reorder":
        bad[0], bad[1] = bad[1], bad[0]
    elif tamper == "alter_price":
        bad[0]["price"]["units"] = "1"
    elif tamper == "alter_description":
        bad[1]["freeFormServiceItem"]["label"]["description"] = "Changed."
    elif tamper == "alter_unknown":
        bad[2]["futureGoogleField"] = {}
    elif tamper == "extra":
        bad.append({"structuredServiceItem": {"serviceTypeId": "unapproved"}})
    else:
        bad[3]["freeFormServiceItem"]["label"]["description"] = "Not approved for this item."
    with pytest.raises(MergeRejected) as r:
        _verify(copy.deepcopy(EXISTING), bad, fills, 0)
    assert r.value.code == "merge_invariant"


# ======================================================================================= 11: the cap
def test_at_most_ten_new_services_per_fix():
    assert MAX_NEW_SERVICES == 10
    ten = tuple(NewCatalogueService(f"job_type_id:s{i}") for i in range(10))
    assert len(merge(_state(), ServicesChange(additions=ten))) == len(EXISTING) + 10
    with pytest.raises(MergeRejected) as r:
        merge(_state(), ServicesChange(additions=ten + (NewCatalogueService("job_type_id:s10"),)))
    assert r.value.code == "too_many_additions"


# ======================================================================================= 12-14: fingerprint
def test_fingerprint_is_deterministic_and_a_sha256():
    fp = services_fingerprint(EXISTING)
    assert re.fullmatch(r"[0-9a-f]{64}", fp)
    assert fp == services_fingerprint(copy.deepcopy(EXISTING)) == services_fingerprint(tuple(EXISTING))
    reordered_keys = [json.loads(json.dumps(i, sort_keys=False)) for i in EXISTING]
    reordered_keys[0] = {"price": EXISTING[0]["price"], "structuredServiceItem": EXISTING[0]["structuredServiceItem"]}
    assert services_fingerprint(reordered_keys) == fp  # JSON object key order carries no meaning
    assert services_fingerprint(_state().items) == fp  # the read state fingerprints the same as Google's list


def _set(path, value):
    def apply(items):
        node = items
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value
    return apply


@pytest.mark.parametrize("mutate", [
    _set((0, "price", "units"), "1501"),
    _set((0, "price", "currencyCode"), "USD"),
    _set((0, "price", "nanos"), 0),
    _set((0, "structuredServiceItem", "description"), "Same-day drains"),  # one character
    _set((0, "structuredServiceItem", "serviceTypeId"), "job_type_id:drain"),
    _set((1, "freeFormServiceItem", "category"), HEATING),
    _set((1, "freeFormServiceItem", "label", "displayName"), "Boiler Checks"),  # case
    _set((1, "freeFormServiceItem", "label", "languageCode"), "en-GB"),
    _set((2, "futureGoogleField", "x"), [1, 3]),  # an unknown field
    _set((2, "anotherUnknownField"), True),  # a new unknown field
    _set((4, "someNewServiceKind", "id"), "y"),
    _set((0, "price", "nanos"), "500000000"),  # int vs string
    _set((1, "freeFormServiceItem", "label", "description"), "Annual check. "),  # trailing space
])
def test_fingerprint_changes_when_any_field_changes(mutate):
    items = copy.deepcopy(EXISTING)
    mutate(items)
    assert services_fingerprint(items) != services_fingerprint(EXISTING)


@pytest.mark.parametrize("change", ["swap", "remove", "append", "duplicate"])
def test_fingerprint_changes_when_the_list_changes_shape_or_order(change):
    items = copy.deepcopy(EXISTING)
    if change == "swap":
        items[0], items[1] = items[1], items[0]
    elif change == "remove":
        items.pop(3)
    elif change == "append":
        items.append({"structuredServiceItem": {"serviceTypeId": "t"}})
    else:
        items.append(copy.deepcopy(items[0]))
    assert services_fingerprint(items) != services_fingerprint(EXISTING)


@pytest.mark.parametrize("bad", [None, "x", {"a": 1}, [1], [{"v": float("nan")}], [{"v": float("inf")}],
                                 [{"v": {1, 2}}]])
def test_fingerprint_refuses_values_without_an_exact_json_form(bad):
    with pytest.raises(MalformedRead):
        services_fingerprint(bad)


# ======================================================================================= pre-write check
class FakeGoogle:
    """Serves whatever `current` holds on every read; records every call. Never real Google."""

    def __init__(self, raw: dict):
        self.current, self.reads, self.writes = raw, 0, []

    async def get_location_services(self, *, access_token, location_resource):
        self.reads += 1
        return copy.deepcopy(self.current)

    async def patch_location_service_items(self, *, access_token, location_resource, service_items, validate_only):
        self.writes.append((validate_only, copy.deepcopy(service_items)))
        return {}


async def _attempt(google: FakeGoogle, expected_fingerprint: str, change: ServicesChange):
    """What the worker will do (P3.6): a fresh read and the check, then — only with a prepared body — dry run and
    write. Returns the refusal, if any."""
    try:
        prepared = await read_and_prepare(google, access_token="t", location_resource="locations/67890",
                                          expected_fingerprint=expected_fingerprint, change=change)
    except WriteRefused as refused:
        return refused
    for validate_only in (True, False):
        await google.patch_location_service_items(access_token="t", location_resource="locations/67890",
                                                  service_items=prepared.items, validate_only=validate_only)
    return prepared


def _proposal_fingerprint(raw) -> str:
    return baseline(raw).fingerprint


@pytest.mark.asyncio
async def test_an_unchanged_list_is_merged_and_written_whole():
    google = FakeGoogle(_raw())
    prepared = await _attempt(google, _proposal_fingerprint(_raw()), CHANGE)
    assert google.reads == 1
    assert [v for v, _ in google.writes] == [True, False]
    assert google.writes[1][1] == prepared.items == merge(_state(), CHANGE)
    assert prepared.before_fingerprint == services_fingerprint(EXISTING)
    assert prepared.after_fingerprint == services_fingerprint(prepared.items)


@pytest.mark.parametrize("edit", ["description_changed", "service_removed", "service_added", "reordered",
                                  "price_changed", "unknown_field_changed"])
@pytest.mark.asyncio
async def test_a_concurrent_google_side_modification_blocks_the_write(edit):
    proposed_against = _proposal_fingerprint(_raw())
    google = FakeGoogle(_raw())
    items = google.current["serviceItems"]  # someone edits the profile on Google after the owner approved
    if edit == "description_changed":
        items[0]["structuredServiceItem"]["description"] = "Edited on Google."
    elif edit == "service_removed":
        items.pop(1)
    elif edit == "service_added":
        items.append({"structuredServiceItem": {"serviceTypeId": "job_type_id:new_on_google"}})
    elif edit == "reordered":
        items.reverse()
    elif edit == "price_changed":
        items[3]["price"]["units"] = "350"
    else:
        items[2]["futureGoogleField"]["x"].append(3)
    refused = await _attempt(google, proposed_against, CHANGE)
    assert isinstance(refused, WriteRefused) and refused.reason is Refusal.LIST_CHANGED
    assert refused.terminal and refused.needs_new_proposal and refused.consume_attempt is False
    assert google.writes == []  # neither the dry run nor the write


@pytest.mark.parametrize("metadata, reason, terminal", [
    ({"canModifyServiceList": False}, Refusal.NOT_EDITABLE, True),
    ({}, Refusal.EDITABILITY_UNKNOWN, False),
    ({"canModifyServiceList": "true"}, Refusal.EDITABILITY_UNKNOWN, False),
])
@pytest.mark.asyncio
async def test_no_write_when_editability_is_false_or_unknown(metadata, reason, terminal):
    expected = services_fingerprint(EXISTING)
    google = FakeGoogle(_raw(metadata=metadata))
    refused = await _attempt(google, expected, CHANGE)
    assert isinstance(refused, WriteRefused) and refused.reason is reason
    assert refused.terminal is terminal and refused.consume_attempt is False
    assert google.writes == []
    with pytest.raises(WriteRefused):
        baseline(_raw(metadata=metadata))  # and no proposal can be based on such a list either


@pytest.mark.parametrize("raw", [
    None, {}, {"name": ""}, {"name": "locations/1", "serviceItems": "x"},
    {"name": "locations/1", "serviceItems": [{"v": float("nan")}], "metadata": {"canModifyServiceList": True}},
    {"name": "locations/1", "serviceItems": [1], "metadata": {"canModifyServiceList": True}},
])
@pytest.mark.asyncio
async def test_no_write_when_the_current_list_cannot_be_interpreted(raw):
    google = FakeGoogle(raw)
    refused = await _attempt(google, services_fingerprint(EXISTING), CHANGE)
    assert isinstance(refused, WriteRefused) and refused.reason is Refusal.UNREADABLE
    assert refused.terminal is False and refused.consume_attempt is False
    assert google.writes == []


@pytest.mark.asyncio
async def test_a_change_that_cannot_be_merged_is_refused_before_any_write():
    google = FakeGoogle(_raw())
    bad = ServicesChange(fills=(DescriptionFill(0, "Overwrite attempt."),))  # item 0 already has a description
    refused = await _attempt(google, services_fingerprint(EXISTING), bad)
    assert refused.reason is Refusal.MERGE_REJECTED and refused.detail == "fill_target_already_described"
    assert refused.terminal and google.writes == []


@pytest.mark.parametrize("expected", ["", None, "0" * 64, services_fingerprint(EXISTING[:1])])
def test_a_missing_or_wrong_expected_fingerprint_is_never_accepted(expected):
    with pytest.raises(WriteRefused) as r:
        prepare_write(_raw(), expected_fingerprint=expected, change=CHANGE)
    assert r.value.reason is Refusal.LIST_CHANGED

"""GMB-10B-2: pure-function unit tests for `app.services.post_topic_selection`
— no DB, no HTTP, no Google client. `test_gmb_post_generation_service.py`
covers the end-to-end wiring (DB-backed history query, persistence,
manual override, generation integration); this file isolates the
selection ALGORITHM itself: priority chain, eligibility, rotation,
tie-breaking, and identity construction.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.services.post_topic_selection import (
    TOPIC_KIND_GOOGLE_PRIMARY_CATEGORY,
    TOPIC_KIND_GOOGLE_SERVICE_FREE_FORM,
    TOPIC_KIND_GOOGLE_SERVICE_STRUCTURED,
    TOPIC_KIND_MANUAL,
    TOPIC_KIND_NONE,
    eligible_service_candidates,
    free_form_topic_key,
    resolve_selected_topic,
    select_least_recently_used_service,
)

_NOW = datetime(2026, 9, 24, tzinfo=timezone.utc)


def _structured(service_type_id: str, display_name: str | None, *, resolved: bool = True) -> dict:
    item: dict = {"kind": "structured", "service_type_id": service_type_id, "resolved": resolved}
    if display_name is not None:
        item["display_name"] = display_name
    return item


def _free_form(category: str, display_name: str) -> dict:
    return {"kind": "free_form", "category": category, "display_name": display_name}


# ----------------------------------------------------------------------
# MANUAL TOPIC (1, 2, 4 — manual identity is #3, covered in the service test)
# ----------------------------------------------------------------------
def test_explicit_manual_topic_wins_over_available_services():
    result = resolve_selected_topic(
        manual_topic="Summer Hair Care",
        service_items=[_structured("haircut", "Haircut")],
        last_used_at={},
    )
    assert result.text == "Summer Hair Care"
    assert result.kind == TOPIC_KIND_MANUAL
    assert result.key is None


def test_manual_topic_does_not_trigger_automatic_service_selection():
    result = resolve_selected_topic(
        manual_topic="Summer Hair Care",
        service_items=[_structured("haircut", "Haircut"), _free_form("cat", "Keratin")],
        last_used_at={},
    )
    # Never silently relabeled as a Google service, even one that exists.
    assert result.label == "Summer Hair Care"
    assert result.kind != TOPIC_KIND_GOOGLE_SERVICE_STRUCTURED
    assert result.kind != TOPIC_KIND_GOOGLE_SERVICE_FREE_FORM


def test_whitespace_only_topic_behaves_like_no_manual_topic():
    with_whitespace = resolve_selected_topic(
        manual_topic="   ", service_items=[_structured("haircut", "Haircut")],
        last_used_at={},
    )
    with_none = resolve_selected_topic(
        manual_topic=None, service_items=[_structured("haircut", "Haircut")],
        last_used_at={},
    )
    with_empty = resolve_selected_topic(
        manual_topic="", service_items=[_structured("haircut", "Haircut")],
        last_used_at={},
    )
    assert with_whitespace.kind == with_none.kind == with_empty.kind == TOPIC_KIND_GOOGLE_SERVICE_STRUCTURED


def test_manual_topic_surrounding_whitespace_is_trimmed_wording_preserved():
    result = resolve_selected_topic(
        manual_topic="  Hair Colour  ", service_items=None, last_used_at={}
    )
    assert result.text == "Hair Colour"


# ----------------------------------------------------------------------
# GOOGLE SERVICES (5-11)
# ----------------------------------------------------------------------
def test_one_google_service_is_selected():
    result = resolve_selected_topic(
        manual_topic=None, service_items=[_structured("haircut", "Haircut")],
        last_used_at={},
    )
    assert result.text == "Haircut"
    assert result.kind == TOPIC_KIND_GOOGLE_SERVICE_STRUCTURED
    assert result.key == "haircut"


def test_structured_service_selected_has_correct_kind_and_key():
    candidates = eligible_service_candidates([_structured("keratin-treatment", "Keratin Treatment")])
    assert len(candidates) == 1
    assert candidates[0].kind == TOPIC_KIND_GOOGLE_SERVICE_STRUCTURED
    assert candidates[0].key == "keratin-treatment"
    assert candidates[0].label == "Keratin Treatment"


def test_free_form_service_selected_has_correct_kind_and_key():
    candidates = eligible_service_candidates([_free_form("categories/gcid:hair_salon", "Student Haircuts")])
    assert len(candidates) == 1
    assert candidates[0].kind == TOPIC_KIND_GOOGLE_SERVICE_FREE_FORM
    assert candidates[0].key == free_form_topic_key("categories/gcid:hair_salon", "Student Haircuts")
    assert candidates[0].label == "Student Haircuts"


def test_unresolved_structured_service_is_excluded():
    candidates = eligible_service_candidates(
        [_structured("some-opaque-id", None, resolved=False), _structured("haircut", "Haircut")]
    )
    assert len(candidates) == 1
    assert candidates[0].key == "haircut"


def test_opaque_service_type_id_is_never_used_as_the_topic():
    """§6: never pass an opaque serviceTypeId into generation as the topic."""
    result = resolve_selected_topic(
        manual_topic=None,
        service_items=[_structured("gcid-opaque-12345", None, resolved=False)],
        last_used_at={},
    )
    assert "gcid-opaque-12345" not in (result.text or "")
    assert result.kind == TOPIC_KIND_NONE


# GMB-11C: the primary category is business context, never a topic tier —
# `resolve_selected_topic` no longer even accepts it.
def test_empty_service_list_yields_no_topic_never_the_category():
    result = resolve_selected_topic(manual_topic=None, service_items=[], last_used_at={})
    assert result.text is None
    assert result.kind == TOPIC_KIND_NONE
    assert result.key is None


def test_all_invalid_services_yield_no_topic():
    result = resolve_selected_topic(
        manual_topic=None,
        service_items=[
            _structured("a", None, resolved=False),
            {"kind": "free_form", "category": "cat"},  # missing display_name
            {"kind": "unknown"},
        ],
        last_used_at={},
    )
    assert result.kind == TOPIC_KIND_NONE
    assert result.text is None


def test_null_service_items_yields_no_topic():
    result = resolve_selected_topic(manual_topic=None, service_items=None, last_used_at={})
    assert result.kind == TOPIC_KIND_NONE


def test_category_is_not_a_parameter_of_topic_selection_any_more():
    import inspect

    assert "primary_category_name" not in inspect.signature(resolve_selected_topic).parameters


def test_owner_may_still_choose_the_category_as_an_explicit_manual_topic():
    result = resolve_selected_topic(manual_topic="Beauty Parlour", service_items=[], last_used_at={})
    assert (result.text, result.kind, result.key) == ("Beauty Parlour", TOPIC_KIND_MANUAL, None)


def test_service_description_is_carried_on_the_candidate_but_not_used_for_selection():
    item = {**_structured("hair-coloring", "Hair coloring"), "description": "  Root touch-ups and full color  "}
    [candidate] = eligible_service_candidates([item, _structured("x", None, resolved=False)])
    assert candidate.description == "Root touch-ups and full color"
    assert eligible_service_candidates([_structured("haircut", "Haircut")])[0].description is None
    assert resolve_selected_topic(manual_topic=None, service_items=[item], last_used_at={}).text == "Hair coloring"


# ----------------------------------------------------------------------
# ROTATION (12-17)
# ----------------------------------------------------------------------
def test_first_generation_picks_deterministic_first_candidate_when_none_used():
    candidates_a = eligible_service_candidates(
        [_structured("a", "Hair Color"), _structured("b", "Keratin"), _structured("c", "Hair Spa")]
    )
    chosen = select_least_recently_used_service(candidates_a, {})
    # None ever used -> tie-break on stable key ("a" < "b" < "c").
    assert chosen.key == "a"


def test_least_recently_used_candidate_is_selected():
    services = [_structured("a", "Hair Color"), _structured("b", "Keratin"), _structured("c", "Hair Spa")]
    last_used_at = {
        "a": _NOW,  # used most recently
        "b": _NOW - timedelta(days=2),  # used two posts ago
        "c": _NOW - timedelta(days=5),  # used five posts ago -> least recently used
    }
    chosen = select_least_recently_used_service(eligible_service_candidates(services), last_used_at)
    assert chosen.key == "c"
    assert chosen.label == "Hair Spa"


def test_rotation_continues_correctly_across_a_third_generation():
    services = [_structured("a", "Hair Color"), _structured("b", "Keratin"), _structured("c", "Hair Spa")]
    candidates = eligible_service_candidates(services)

    # Gen 1: nothing used -> "a" (stable-order tie-break).
    first = select_least_recently_used_service(candidates, {})
    assert first.key == "a"

    # Gen 2: "a" now used -> "b" (still unused, ties with "c" but "b" < "c").
    history_after_1 = {"a": _NOW}
    second = select_least_recently_used_service(candidates, history_after_1)
    assert second.key == "b"

    # Gen 3: "a" and "b" used -> "c" (still unused).
    history_after_2 = {"a": _NOW, "b": _NOW + timedelta(hours=1)}
    third = select_least_recently_used_service(candidates, history_after_2)
    assert third.key == "c"


def test_a_never_used_service_is_preferred_over_any_used_one():
    services = [_structured("a", "Hair Color"), _structured("b", "Keratin")]
    # "a" was used a long time ago; "b" has never been used at all.
    last_used_at = {"a": _NOW - timedelta(days=365)}
    chosen = select_least_recently_used_service(eligible_service_candidates(services), last_used_at)
    assert chosen.key == "b"


def test_a_removed_service_is_no_longer_eligible():
    """If a service disappears from the current `service_items` snapshot
    (removed on Google), it simply cannot be selected again — its
    historical `last_used_at` entry is harmless even if still present in
    the caller-supplied history map (rotation is scoped to CURRENT
    candidates only)."""
    current_services = [_structured("b", "Keratin")]  # "a" no longer present
    last_used_at = {"a": _NOW, "b": _NOW - timedelta(days=10)}
    chosen = select_least_recently_used_service(eligible_service_candidates(current_services), last_used_at)
    assert chosen.key == "b"


def test_a_newly_added_service_becomes_eligible_immediately():
    services_before = [_structured("a", "Hair Color")]
    services_after = [_structured("a", "Hair Color"), _structured("b", "Keratin")]
    last_used_at = {"a": _NOW}  # "a" used, "b" never (it didn't exist yet)

    before = select_least_recently_used_service(eligible_service_candidates(services_before), last_used_at)
    after = select_least_recently_used_service(eligible_service_candidates(services_after), last_used_at)

    assert before.key == "a"  # only candidate available
    assert after.key == "b"  # newly eligible, never used -> preferred over "a"


# ----------------------------------------------------------------------
# IDENTITY (18-21; #22 "generated title cannot alter identity" is a
# service-layer property, covered in test_gmb_post_generation_service.py)
# ----------------------------------------------------------------------
def test_structured_service_stores_stable_service_type_id_as_key():
    result = resolve_selected_topic(
        manual_topic=None, service_items=[_structured("keratin-treatment", "Keratin Treatment")],
        last_used_at={},
    )
    assert result.key == "keratin-treatment"
    assert result.kind == TOPIC_KIND_GOOGLE_SERVICE_STRUCTURED


def test_free_form_service_stores_a_stable_composite_identity():
    key1 = free_form_topic_key("categories/gcid:hair_salon", "Student Haircuts")
    key2 = free_form_topic_key("categories/gcid:hair_salon", "Student Haircuts")
    key3 = free_form_topic_key("categories/gcid:hair_salon", "Prom Styling")
    assert key1 == key2  # stable across repeated computation (i.e. across re-syncs)
    assert key1 != key3  # distinct services never collide


def test_manual_topic_identity_is_distinguishable_from_every_google_kind():
    result = resolve_selected_topic(
        manual_topic="Custom Promo", service_items=None, last_used_at={}
    )
    assert result.kind == TOPIC_KIND_MANUAL
    assert result.kind not in (
        TOPIC_KIND_GOOGLE_SERVICE_STRUCTURED,
        TOPIC_KIND_GOOGLE_SERVICE_FREE_FORM,
        TOPIC_KIND_GOOGLE_PRIMARY_CATEGORY,
    )


# ----------------------------------------------------------------------
# NO-SERVICE FALLBACK (§16)
# ----------------------------------------------------------------------
def test_no_manual_no_services_no_category_preserves_safe_fallback():
    result = resolve_selected_topic(
        manual_topic=None, service_items=None, last_used_at={}
    )
    assert result.text is None
    assert result.kind == TOPIC_KIND_NONE
    assert result.key is None


def test_no_manual_empty_services_blank_category_preserves_safe_fallback():
    result = resolve_selected_topic(
        manual_topic="   ", service_items=[], last_used_at={}
    )
    assert result.text is None
    assert result.kind == TOPIC_KIND_NONE


# ----------------------------------------------------------------------
# DUPLICATES — never merge distinct free-form services (§8, GMB-10B-1 parity)
# ----------------------------------------------------------------------
def test_differently_worded_free_form_services_remain_distinct_candidates():
    services = [_free_form("cat", "Hair Colour"), _free_form("cat", "Hair Coloring")]
    candidates = eligible_service_candidates(services)
    keys = {c.key for c in candidates}
    assert len(keys) == 2

"""GMB-11G pure-function tests: the merged Google + owner service pool and the
unchanged least-recently-used selector running over it. No DB, no HTTP."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.services.post_topic_selection import (
    SERVICE_SOURCE_BOTH,
    SERVICE_SOURCE_GOOGLE,
    SERVICE_SOURCE_OWNER,
    TOPIC_KIND_GOOGLE_SERVICE_FREE_FORM,
    TOPIC_KIND_MANUAL,
    TOPIC_KIND_NONE,
    TOPIC_KIND_OWNER_SERVICE,
    OwnerServiceItem,
    free_form_topic_key,
    merged_service_candidates,
    owner_topic_key,
    resolve_selected_topic,
)

_T0 = datetime(2026, 9, 1, tzinfo=timezone.utc)
_CAT = "categories/gcid:beauty_salon"


def _google(*names: str) -> list[dict]:
    return [{"kind": "free_form", "category": _CAT, "display_name": n} for n in names]


def _owner(*names: str, description: str | None = None) -> list[OwnerServiceItem]:
    return [OwnerServiceItem(name=n, description=description) for n in names]


def test_google_only_pool_is_unchanged():
    [c] = merged_service_candidates(_google("Haircut"), None)
    assert (c.key, c.kind, c.source, c.alias_keys) == (
        free_form_topic_key(_CAT, "Haircut"), TOPIC_KIND_GOOGLE_SERVICE_FREE_FORM, SERVICE_SOURCE_GOOGLE, (),
    )


def test_owner_only_pool_gets_a_stable_owner_identity():
    [c] = merged_service_candidates(None, _owner("Hair Coloring", description="Root touch-ups"))
    assert (c.key, c.label, c.kind, c.source, c.description) == (
        "owner:hair coloring", "Hair Coloring", TOPIC_KIND_OWNER_SERVICE, SERVICE_SOURCE_OWNER, "Root touch-ups",
    )
    assert owner_topic_key("Hair Coloring") == owner_topic_key("HAIR COLORING")
    assert len(TOPIC_KIND_OWNER_SERVICE) <= 32  # fits gmb_post_generation_attempts.topic_kind
    assert GmbPostGenerationAttempt.__table__.c.topic_kind.type.length == 32


def test_exact_case_insensitive_match_is_one_candidate_keeping_googles_key():
    pool = merged_service_candidates(_google("Hair Coloring", "Haircut"), _owner("hair coloring", "Facial",
                                                                                description="From the owner"))
    assert [c.label for c in pool] == ["Hair Coloring", "Haircut", "Facial"]
    both = pool[0]
    assert both.key == free_form_topic_key(_CAT, "Hair Coloring")  # Google identity unchanged
    assert both.alias_keys == ("owner:hair coloring",)
    assert both.source == SERVICE_SOURCE_BOTH
    assert both.description == "From the owner"  # the owner's description is preferred
    assert [c.source for c in pool] == [SERVICE_SOURCE_BOTH, SERVICE_SOURCE_GOOGLE, SERVICE_SOURCE_OWNER]


def test_spelling_variants_are_never_merged():
    pool = merged_service_candidates(_google("Hair Coloring"), _owner("Hair Colour"))
    assert [(c.label, c.source) for c in pool] == [("Hair Coloring", "GOOGLE"), ("Hair Colour", "OWNER")]


def test_google_description_kept_when_owner_has_none():
    google = [{"kind": "free_form", "category": _CAT, "display_name": "Facial", "description": "Google text"}]
    [c] = merged_service_candidates(google, _owner("facial"))
    assert (c.source, c.description) == (SERVICE_SOURCE_BOTH, "Google text")


def test_a_wiped_or_removed_google_service_leaves_the_owner_service():
    assert [c.source for c in merged_service_candidates(None, _owner("Facial"))] == [SERVICE_SOURCE_OWNER]
    assert [c.source for c in merged_service_candidates([], _owner("Facial"))] == [SERVICE_SOURCE_OWNER]


def test_lru_rotates_across_the_combined_pool_deterministically():
    google, owner = _google("Haircut"), _owner("Facial")
    haircut, facial = free_form_topic_key(_CAT, "Haircut"), "owner:facial"
    first = resolve_selected_topic(manual_topic=None, service_items=google, last_used_at={}, owner_services=owner)
    assert first.key == haircut  # never-used tie broken by key, deterministically ('categories/…' < 'owner:…')
    second = resolve_selected_topic(manual_topic=None, service_items=google,
                                    last_used_at={haircut: _T0}, owner_services=owner)
    assert (second.key, second.kind, second.label) == (facial, TOPIC_KIND_OWNER_SERVICE, "Facial")
    third = resolve_selected_topic(manual_topic=None, service_items=google,
                                   last_used_at={haircut: _T0, facial: _T0 + timedelta(hours=1)}, owner_services=owner)
    assert third.key == haircut


def test_a_both_service_uses_the_later_of_its_two_identities():
    google, owner = _google("Hair Coloring", "Haircut"), _owner("hair coloring")
    coloring, haircut = free_form_topic_key(_CAT, "Hair Coloring"), free_form_topic_key(_CAT, "Haircut")
    # Google identity old, owner alias used recently -> the BOTH service counts as recently used
    used = {coloring: _T0, "owner:hair coloring": _T0 + timedelta(days=5), haircut: _T0 + timedelta(days=1)}
    chosen = resolve_selected_topic(manual_topic=None, service_items=google, last_used_at=used, owner_services=owner)
    assert chosen.key == haircut


def test_manual_topic_still_wins_and_empty_pools_mean_no_topic():
    manual = resolve_selected_topic(manual_topic="Bridal prep", service_items=_google("Haircut"), last_used_at={},
                                    owner_services=_owner("Facial"))
    assert (manual.kind, manual.text) == (TOPIC_KIND_MANUAL, "Bridal prep")
    none = resolve_selected_topic(manual_topic=None, service_items=[], last_used_at={}, owner_services=[])
    assert none.kind == TOPIC_KIND_NONE


def test_duplicate_owner_items_are_collapsed():
    assert [c.label for c in merged_service_candidates(None, _owner("Facial", "FACIAL"))] == ["Facial"]

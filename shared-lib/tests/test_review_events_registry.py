"""RC-1: the three Review Collector funnel events must round-trip through
`EVENT_REGISTRY` exactly like every other event — review-service's outbox
worker rebuilds the concrete class purely by `event_name` and calls
`.model_validate()` on the stored dict, so a class missing from the
registry (or a class/`event_name` mismatch) would silently break
publication.
"""

from sendlo_shared.event_bus import (
    EVENT_REGISTRY,
    ReviewPageViewedEvent,
    ReviewRatingSelectedEvent,
    ReviewSessionStartedEvent,
)

_PAGE_VIEWED = ReviewPageViewedEvent(
    business_id="b1", location_id="l1", campaign_id="c1", public_token="7xK92mQp", device="mobile"
)
_SESSION_STARTED = ReviewSessionStartedEvent(
    business_id="b1", location_id="l1", campaign_id="c1", session_id="s1"
)
_RATING_SELECTED = ReviewRatingSelectedEvent(
    business_id="b1", location_id="l1", campaign_id="c1", session_id="s1", rating=5, route="GOOGLE"
)


def test_all_three_names_are_registered():
    assert EVENT_REGISTRY["review.page_viewed"] is ReviewPageViewedEvent
    assert EVENT_REGISTRY["review.session_started"] is ReviewSessionStartedEvent
    assert EVENT_REGISTRY["review.rating_selected"] is ReviewRatingSelectedEvent


def test_events_round_trip_through_model_dump_and_registry_lookup():
    for event in (_PAGE_VIEWED, _SESSION_STARTED, _RATING_SELECTED):
        payload = event.model_dump(mode="json")
        rehydrated = EVENT_REGISTRY[payload["event_name"]].model_validate(payload)
        assert rehydrated == event


def test_correlation_chain_ids_are_carried_on_every_event():
    for event in (_PAGE_VIEWED, _SESSION_STARTED, _RATING_SELECTED):
        payload = event.model_dump(mode="json")
        assert payload["business_id"] == "b1"
        assert payload["location_id"] == "l1"
        assert payload["campaign_id"] == "c1"


def test_rating_event_carries_rating_and_server_decided_route():
    payload = _RATING_SELECTED.model_dump(mode="json")
    assert payload["rating"] == 5
    assert payload["route"] == "GOOGLE"


def test_route_is_constrained_to_google_or_private():
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ReviewRatingSelectedEvent(
            business_id="b", location_id="l", campaign_id="c", session_id="s", rating=5, route="MAYBE"
        )

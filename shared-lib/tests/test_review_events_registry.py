"""RC-1 + RC-2: the Review Collector funnel events must round-trip through
`EVENT_REGISTRY` exactly like every other event — review-service's outbox
worker rebuilds the concrete class purely by `event_name` and calls
`.model_validate()` on the stored dict, so a class missing from the
registry (or a class/`event_name` mismatch) would silently break
publication.
"""

from sendlo_shared.event_bus import (
    EVENT_REGISTRY,
    ReviewCollectedEvent,
    ReviewPageViewedEvent,
    ReviewPrivateFeedbackSubmittedEvent,
    ReviewQuestionAnsweredEvent,
    ReviewQuestionnaireCompletedEvent,
    ReviewQuestionnairePublishedEvent,
    ReviewRatingSelectedEvent,
    ReviewServiceSelectedEvent,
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
_SERVICE_SELECTED = ReviewServiceSelectedEvent(
    business_id="b1",
    location_id="l1",
    campaign_id="c1",
    session_id="s1",
    service_ids=["svc1", "svc2"],
    service_slugs=["haircut", "nails"],
    question_set_version_ids=["v1", "v2"],
)
_QUESTION_ANSWERED = ReviewQuestionAnsweredEvent(
    business_id="b1",
    location_id="l1",
    campaign_id="c1",
    session_id="s1",
    question_id="q1",
    question_set_version_id="v1",
    question_kind="SINGLE_SELECT",
)
_QUESTIONNAIRE_COMPLETED = ReviewQuestionnaireCompletedEvent(
    business_id="b1",
    location_id="l1",
    campaign_id="c1",
    session_id="s1",
    service_ids=["svc1"],
    question_count=4,
    answered_count=3,
)
_QUESTIONNAIRE_PUBLISHED = ReviewQuestionnairePublishedEvent(
    business_id="b1",
    service_id="svc1",
    service_slug="haircut",
    question_set_version_id="v2",
    previous_version_id="v1",
    generated_by="AI",
    question_count=4,
)
_PRIVATE_FEEDBACK_SUBMITTED = ReviewPrivateFeedbackSubmittedEvent(
    business_id="b1",
    location_id="l1",
    campaign_id="c1",
    session_id="s1",
    rating=2,
    private_feedback_id="pf1",
    text_length=42,
)
_REVIEW_COLLECTED = ReviewCollectedEvent(
    business_id="b1",
    location_id="l1",
    campaign_id="c1",
    session_id="s1",
    rating=5,
    review_collection_id="rc1",
    service_ids=["svc1"],
    question_set_version_ids=["v1"],
    question_count=4,
    answered_count=4,
    words_length=88,
)

# The funnel events (carry the full customer correlation chain).
_FUNNEL = (
    _PAGE_VIEWED,
    _SESSION_STARTED,
    _RATING_SELECTED,
    _SERVICE_SELECTED,
    _QUESTION_ANSWERED,
    _QUESTIONNAIRE_COMPLETED,
    _PRIVATE_FEEDBACK_SUBMITTED,
    _REVIEW_COLLECTED,
)
_ALL = (*_FUNNEL, _QUESTIONNAIRE_PUBLISHED)


def test_all_names_are_registered():
    assert EVENT_REGISTRY["review.page_viewed"] is ReviewPageViewedEvent
    assert EVENT_REGISTRY["review.session_started"] is ReviewSessionStartedEvent
    assert EVENT_REGISTRY["review.rating_selected"] is ReviewRatingSelectedEvent
    assert EVENT_REGISTRY["review.service_selected"] is ReviewServiceSelectedEvent
    assert EVENT_REGISTRY["review.question_answered"] is ReviewQuestionAnsweredEvent
    assert EVENT_REGISTRY["review.questionnaire_completed"] is ReviewQuestionnaireCompletedEvent
    assert EVENT_REGISTRY["review.questionnaire_published"] is ReviewQuestionnairePublishedEvent
    assert (
        EVENT_REGISTRY["review.private_feedback_submitted"]
        is ReviewPrivateFeedbackSubmittedEvent
    )
    assert EVENT_REGISTRY["review.review_collected"] is ReviewCollectedEvent


def test_rc3_completion_events_carry_no_customer_text():
    """The two RC-3 terminal events carry only lengths / ids / counts —
    never the customer's private feedback or their own words."""
    pf = _PRIVATE_FEEDBACK_SUBMITTED.model_dump(mode="json")
    assert set(pf) == {
        "event_id",
        "event_name",
        "event_version",
        "correlation_id",
        "occurred_at",
        "business_id",
        "location_id",
        "campaign_id",
        "session_id",
        "rating",
        "private_feedback_id",
        "text_length",
    }

    rc = _REVIEW_COLLECTED.model_dump(mode="json")
    assert set(rc) == {
        "event_id",
        "event_name",
        "event_version",
        "correlation_id",
        "occurred_at",
        "business_id",
        "location_id",
        "campaign_id",
        "session_id",
        "rating",
        "review_collection_id",
        "service_ids",
        "question_set_version_ids",
        "question_count",
        "answered_count",
        "words_length",
    }


def test_events_round_trip_through_model_dump_and_registry_lookup():
    for event in _ALL:
        payload = event.model_dump(mode="json")
        rehydrated = EVENT_REGISTRY[payload["event_name"]].model_validate(payload)
        assert rehydrated == event


def test_funnel_events_carry_the_correlation_chain():
    for event in _FUNNEL:
        payload = event.model_dump(mode="json")
        assert payload["business_id"] == "b1"
        assert payload["location_id"] == "l1"
        assert payload["campaign_id"] == "c1"


def test_questionnaire_published_is_a_config_event_no_session_chain():
    payload = _QUESTIONNAIRE_PUBLISHED.model_dump(mode="json")
    assert "session_id" not in payload and "campaign_id" not in payload
    assert payload["generated_by"] == "AI"
    assert payload["business_id"] == "b1"  # null for a global template
    # global-template form
    glob = ReviewQuestionnairePublishedEvent(
        service_id="s", service_slug="x", question_set_version_id="v",
        generated_by="MANUAL", question_count=1,
    )
    assert glob.model_dump(mode="json")["business_id"] is None


def test_questionnaire_published_generated_by_is_constrained():
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ReviewQuestionnairePublishedEvent(
            service_id="s", service_slug="x", question_set_version_id="v",
            generated_by="ROBOT", question_count=1,
        )


def test_rc2_events_are_registered_once_each():
    names = [
        e.model_fields["event_name"].default
        for e in (
            ReviewServiceSelectedEvent,
            ReviewQuestionAnsweredEvent,
            ReviewQuestionnaireCompletedEvent,
        )
    ]
    assert len(set(names)) == 3
    for n in names:
        assert n in EVENT_REGISTRY


def test_question_answered_carries_no_answer_content():
    payload = _QUESTION_ANSWERED.model_dump(mode="json")
    # Only which question / version / kind — never the answer text or options.
    assert set(payload) == {
        "event_id",
        "event_name",
        "event_version",
        "correlation_id",
        "occurred_at",
        "business_id",
        "location_id",
        "campaign_id",
        "session_id",
        "question_id",
        "question_set_version_id",
        "question_kind",
    }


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

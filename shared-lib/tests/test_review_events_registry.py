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
    ReviewCopiedEvent,
    ReviewEditedEvent,
    ReviewGeneratedEvent,
    ReviewGenerationFailedEvent,
    ReviewGoogleRedirectedEvent,
    ReviewNicheQuestionnairePublishedEvent,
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
_NICHE_QUESTIONNAIRE_PUBLISHED = ReviewNicheQuestionnairePublishedEvent(
    business_id=None,
    niche_id="n1",
    niche_slug="beauty-salon",
    question_set_version_id="v9",
    previous_version_id=None,
    generated_by="AI",
    question_count=1,
)
_PRIVATE_FEEDBACK_SUBMITTED = ReviewPrivateFeedbackSubmittedEvent(
    user_id="u1",
    business_id="b1",
    location_id="l1",
    campaign_id="c1",
    session_id="s1",
    rating=2,
    private_feedback_id="pf1",
    text_length=42,
)
_REVIEW_COLLECTED = ReviewCollectedEvent(
    user_id="u1",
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
_REVIEW_GENERATED = ReviewGeneratedEvent(
    business_id="b1",
    location_id="l1",
    campaign_id="c1",
    session_id="s1",
    rating=5,
    generated_review_id="gr1",
    attempt=2,
    provider="template",
    model="structural-v1",
    generated_text_length=140,
)
_REVIEW_GENERATION_FAILED = ReviewGenerationFailedEvent(
    business_id="b1",
    location_id="l1",
    campaign_id="c1",
    session_id="s1",
    attempt=3,
    error_kind="TIMEOUT",
)
_REVIEW_EDITED = ReviewEditedEvent(
    business_id="b1",
    location_id="l1",
    campaign_id="c1",
    session_id="s1",
    generated_review_id="gr1",
    edited_text_length=155,
)
_REVIEW_COPIED = ReviewCopiedEvent(
    business_id="b1",
    location_id="l1",
    campaign_id="c1",
    session_id="s1",
    generated_review_id="gr1",
    source="EDITED",
    effective_text_length=155,
    copy_count=2,
)
_REVIEW_GOOGLE_REDIRECTED = ReviewGoogleRedirectedEvent(
    business_id="b1",
    location_id="l1",
    campaign_id="c1",
    session_id="s1",
    generated_review_id="gr1",
    redirect_count=1,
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
    _REVIEW_GENERATED,
    _REVIEW_GENERATION_FAILED,
    _REVIEW_EDITED,
    _REVIEW_COPIED,
    _REVIEW_GOOGLE_REDIRECTED,
)
_ALL = (*_FUNNEL, _QUESTIONNAIRE_PUBLISHED, _NICHE_QUESTIONNAIRE_PUBLISHED)


def test_all_names_are_registered():
    assert EVENT_REGISTRY["review.page_viewed"] is ReviewPageViewedEvent
    assert EVENT_REGISTRY["review.session_started"] is ReviewSessionStartedEvent
    assert EVENT_REGISTRY["review.rating_selected"] is ReviewRatingSelectedEvent
    assert EVENT_REGISTRY["review.service_selected"] is ReviewServiceSelectedEvent
    assert EVENT_REGISTRY["review.question_answered"] is ReviewQuestionAnsweredEvent
    assert EVENT_REGISTRY["review.questionnaire_completed"] is ReviewQuestionnaireCompletedEvent
    assert EVENT_REGISTRY["review.questionnaire_published"] is ReviewQuestionnairePublishedEvent
    assert (
        EVENT_REGISTRY["review.niche_questionnaire_published"]
        is ReviewNicheQuestionnairePublishedEvent
    )
    assert (
        EVENT_REGISTRY["review.private_feedback_submitted"]
        is ReviewPrivateFeedbackSubmittedEvent
    )
    assert EVENT_REGISTRY["review.review_collected"] is ReviewCollectedEvent
    assert EVENT_REGISTRY["review.review_generated"] is ReviewGeneratedEvent
    assert EVENT_REGISTRY["review.review_generation_failed"] is ReviewGenerationFailedEvent
    assert EVENT_REGISTRY["review.review_edited"] is ReviewEditedEvent
    assert EVENT_REGISTRY["review.review_copied"] is ReviewCopiedEvent
    assert EVENT_REGISTRY["review.google_redirected"] is ReviewGoogleRedirectedEvent


def test_rc5_handoff_events_carry_no_review_text_and_no_url():
    """`review.review_copied` / `review.google_redirected` carry only ids /
    counts / a length / a coarse source flag — never review or customer
    text, and the redirect event carries no URL."""
    copied = _REVIEW_COPIED.model_dump(mode="json")
    assert set(copied) == {
        "event_id",
        "event_name",
        "event_version",
        "correlation_id",
        "occurred_at",
        "business_id",
        "location_id",
        "campaign_id",
        "session_id",
        "generated_review_id",
        "source",
        "effective_text_length",
        "copy_count",
    }
    assert copied["source"] in ("GENERATED", "EDITED")

    redirected = _REVIEW_GOOGLE_REDIRECTED.model_dump(mode="json")
    assert set(redirected) == {
        "event_id",
        "event_name",
        "event_version",
        "correlation_id",
        "occurred_at",
        "business_id",
        "location_id",
        "campaign_id",
        "session_id",
        "generated_review_id",
        "redirect_count",
    }
    assert "google_review_url" not in redirected and "url" not in redirected


def test_rc5_copied_source_is_constrained():
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ReviewCopiedEvent(
            business_id="b", location_id="l", campaign_id="c", session_id="s",
            generated_review_id="g", source="PASTED", effective_text_length=1, copy_count=1,
        )


def test_rc4_generation_events_carry_no_review_text():
    """The three RC-4 events carry only ids / counts / lengths / provider —
    never the generated or edited review text."""
    gen = _REVIEW_GENERATED.model_dump(mode="json")
    assert set(gen) == {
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
        "generated_review_id",
        "attempt",
        "provider",
        "model",
        "generated_text_length",
    }
    failed = _REVIEW_GENERATION_FAILED.model_dump(mode="json")
    assert set(failed) == {
        "event_id",
        "event_name",
        "event_version",
        "correlation_id",
        "occurred_at",
        "business_id",
        "location_id",
        "campaign_id",
        "session_id",
        "attempt",
        "error_kind",
    }
    edited = _REVIEW_EDITED.model_dump(mode="json")
    assert set(edited) == {
        "event_id",
        "event_name",
        "event_version",
        "correlation_id",
        "occurred_at",
        "business_id",
        "location_id",
        "campaign_id",
        "session_id",
        "generated_review_id",
        "edited_text_length",
    }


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
        "user_id",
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
        "user_id",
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


def test_rc3_completion_events_are_version_2_with_the_owner():
    """Phase 1B: both terminal events name the business owner
    (`user_id`) so notification-service can address the owner."""
    for event in (_PRIVATE_FEEDBACK_SUBMITTED, _REVIEW_COLLECTED):
        payload = event.model_dump(mode="json")
        assert payload["event_version"] == 2
        assert payload["user_id"] == "u1"


def test_rc3_completion_events_still_accept_version_1_payloads():
    """A version-1 row already in the review outbox (no `user_id`) must
    still rebuild on retry — the publisher rehydrates rows through the
    registry, so a required field would strand them as FAILED."""
    for event in (_PRIVATE_FEEDBACK_SUBMITTED, _REVIEW_COLLECTED):
        payload = event.model_dump(mode="json")
        del payload["user_id"]
        payload["event_version"] = 1
        rebuilt = EVENT_REGISTRY[payload["event_name"]].model_validate(payload)
        assert rebuilt.user_id is None
        assert rebuilt.event_version == 1
        assert rebuilt.event_id == event.event_id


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


def test_niche_questionnaire_published_carries_niche_not_service():
    """RC-8: the combined-questionnaire event addresses a niche, never a
    single service — distinguishing it from its per-service sibling."""
    payload = _NICHE_QUESTIONNAIRE_PUBLISHED.model_dump(mode="json")
    assert "service_id" not in payload and "service_slug" not in payload
    assert payload["niche_id"] == "n1"
    assert payload["niche_slug"] == "beauty-salon"
    assert "session_id" not in payload and "campaign_id" not in payload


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

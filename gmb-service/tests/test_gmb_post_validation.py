"""Unit tests for `validate_post_output` — plausibility/structural checks
on the STRUCTURED (`parsed`) output only (see that module's docstring)."""

from app.models.enums import GmbPostType
from app.services.ai.post_input import GMBPostGenerationInput
from app.services.ai.post_validation import validate_post_output


def _input(**overrides) -> GMBPostGenerationInput:
    defaults = dict(
        post_type=GmbPostType.UPDATE,
        business_name="Skyra Unisex Salon",
        category="Hair Salon",
        description=None,
        brand_tone=None,
        brand_instructions=None,
        forbidden_topics=[],
        preferred_phrases=[],
        sign_off=None,
        language="en",
        topic="New menu",
        details=None,
        cta_text=None,
        offer_details=None,
        event_details=None,
        max_chars=200,
    )
    defaults.update(overrides)
    return GMBPostGenerationInput(**defaults)


def test_none_parsed_is_malformed():
    ok, reason = validate_post_output(None, _input())
    assert not ok and reason == "malformed_structured_output"


def test_non_string_body_is_malformed():
    ok, reason = validate_post_output({"body": 123, "title": None, "cta_text": None}, _input())
    assert not ok and reason == "malformed_structured_output"


def test_missing_body_key_is_malformed():
    ok, reason = validate_post_output({"title": "Hi", "cta_text": None}, _input())
    assert not ok and reason == "malformed_structured_output"


def test_non_string_title_is_malformed():
    ok, reason = validate_post_output({"body": "Come visit us today!", "title": 5, "cta_text": None}, _input())
    assert not ok and reason == "malformed_structured_output"


def test_empty_body_rejected():
    ok, reason = validate_post_output({"body": "", "title": None, "cta_text": None}, _input())
    assert not ok and reason == "empty"


def test_too_short_body_rejected():
    ok, reason = validate_post_output({"body": "Hi.", "title": None, "cta_text": None}, _input())
    assert not ok and reason == "too_short"


def test_too_long_body_rejected():
    ok, reason = validate_post_output(
        {"body": "x" * 500, "title": None, "cta_text": None}, _input(max_chars=200)
    )
    assert not ok and reason == "too_long"


def test_control_chars_rejected():
    ok, reason = validate_post_output(
        {"body": "Come visit us today!\x00\x01", "title": None, "cta_text": None}, _input()
    )
    assert not ok and reason == "control_chars"


def test_ai_self_disclosure_rejected():
    ok, reason = validate_post_output(
        {"body": "As an AI language model, here's our update!", "title": None, "cta_text": None},
        _input(),
    )
    assert not ok and reason == "ai_self_disclosure"


def test_unsupported_offer_rejected_when_not_grounded():
    ok, reason = validate_post_output(
        {"body": "Come visit us and enjoy a 20% discount this week!", "title": None, "cta_text": None},
        _input(),
    )
    assert not ok and reason == "unsupported_offer"


def test_offer_word_allowed_when_grounded_in_offer_details():
    inp = _input(post_type=GmbPostType.OFFER, offer_details="20% off all haircuts until Friday")
    ok, _reason = validate_post_output(
        {"body": "Enjoy our 20% off haircuts, valid until Friday!", "title": None, "cta_text": None}, inp
    )
    assert ok


def test_valid_post_accepted():
    ok, reason = validate_post_output(
        {"body": "We just launched our new winter treatments — come check them out!",
         "title": "New winter treatments", "cta_text": "Book Now"},
        _input(),
    )
    assert ok and reason is None

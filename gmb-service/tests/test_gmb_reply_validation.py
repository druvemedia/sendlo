"""Unit tests for `validate_reply_output` — plausibility/structural checks
only (see that module's docstring for what it can and cannot catch)."""

from app.services.ai.input import GMBReplyGenerationInput
from app.services.ai.reply_validation import validate_reply_output


def _input(**overrides) -> GMBReplyGenerationInput:
    defaults = dict(
        review_text="Great service, will come back!",
        star_rating=5,
        reviewer_display_name="Jane D.",
        business_name="Skyra Unisex Salon",
        category="Hair Salon",
        brand_tone=None,
        brand_instructions=None,
        forbidden_topics=[],
        preferred_phrases=[],
        sign_off=None,
        escalation_contact=None,
        language="en",
        max_chars=200,
    )
    defaults.update(overrides)
    return GMBReplyGenerationInput(**defaults)


def test_empty_output_rejected():
    ok, reason = validate_reply_output("", _input())
    assert not ok and reason == "empty"


def test_too_short_output_rejected():
    ok, reason = validate_reply_output("Hi.", _input())
    assert not ok and reason == "too_short"


def test_too_long_output_rejected():
    ok, reason = validate_reply_output("x" * 500, _input(max_chars=200))
    assert not ok and reason == "too_long"


def test_control_chars_rejected():
    ok, reason = validate_reply_output("Thanks so much!\x00\x01", _input())
    assert not ok and reason == "control_chars"


def test_unexpected_structured_output_rejected():
    ok, reason = validate_reply_output('{"reply": "Thanks!"}', _input())
    assert not ok and reason == "unexpected_structured_output"


def test_ai_self_disclosure_rejected():
    ok, reason = validate_reply_output(
        "As an AI language model, I appreciate your review!", _input()
    )
    assert not ok and reason == "ai_self_disclosure"


def test_unsupported_offer_rejected_when_not_grounded():
    ok, reason = validate_reply_output(
        "Thanks for the review! Enjoy a 10% discount on your next visit.", _input()
    )
    assert not ok and reason == "unsupported_offer"


def test_offer_word_allowed_when_grounded_in_review_text():
    inp = _input(review_text="I loved the discount you gave me last time!")
    ok, _reason = validate_reply_output(
        "So glad you enjoyed the discount — thanks for the kind words!", inp
    )
    assert ok


def test_offer_word_allowed_when_grounded_in_business_context():
    inp = _input(preferred_phrases=["loyalty discount"])
    ok, _reason = validate_reply_output(
        "Thanks for being a loyal customer — don't forget to ask about our discount!", inp
    )
    assert ok


def test_valid_plain_reply_accepted():
    ok, reason = validate_reply_output(
        "Thank you so much for the kind words, Jane! We're thrilled you enjoyed your visit.",
        _input(),
    )
    assert ok and reason is None

"""Unit tests for `validate_post_output` — plausibility/structural checks
on the STRUCTURED (`parsed`) output only (see that module's docstring).

Also covers `validate_structured_cta` (GMB-8) — OWNER-INPUT-ONLY
structured `callToAction` validation, entirely independent of the
AI-output checks above."""

from app.models.enums import GmbPostCtaActionType, GmbPostType
from app.services.ai.post_input import GMBPostGenerationInput
from app.services.ai.post_validation import validate_post_output, validate_structured_cta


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


# GMB-11A.1: an accepted AI body must be a developed post (see
# test_gmb_post_substance.py), so single-sentence fixtures get neutral,
# grounded development appended; the sentence under test is unchanged.
_DEVELOPMENT = (
    " A good appointment starts with a relaxed conversation about the look you have in mind."
    " Our stylists explain each step before anything begins, so you always know what to expect."
    " Bring reference photos if you have them, because pictures make your idea easier to understand."
)


def test_offer_word_allowed_when_grounded_in_offer_details():
    inp = _input(
        post_type=GmbPostType.OFFER, offer_details="20% off all haircuts until Friday", max_chars=1500
    )
    ok, _reason = validate_post_output(
        {"body": "Enjoy our 20% off haircuts, valid until Friday!" + _DEVELOPMENT, "title": None, "cta_text": None},
        inp,
    )
    assert ok


def test_valid_post_accepted():
    ok, reason = validate_post_output(
        {"body": "We just launched our new winter treatments — come check them out!" + _DEVELOPMENT,
         "title": "New winter treatments", "cta_text": "Book Now"},
        _input(max_chars=1500),
    )
    assert ok and reason is None


# ----------------------------------------------------------------------
# GMB-8: validate_structured_cta (OWNER-INPUT-ONLY, independent of the
# AI-output validation above).
# ----------------------------------------------------------------------
def test_cta_enum_contains_exactly_six_supported_non_deprecated_types():
    assert {t.value for t in GmbPostCtaActionType} == {
        "BOOK", "ORDER", "SHOP", "LEARN_MORE", "SIGN_UP", "CALL",
    }
    assert "GET_OFFER" not in {t.value for t in GmbPostCtaActionType}


def test_no_action_type_and_no_url_is_valid():
    ok, reason = validate_structured_cta(None, None)
    assert ok and reason is None


def test_book_with_url_is_valid():
    ok, reason = validate_structured_cta("BOOK", "https://example.com/book")
    assert ok and reason is None


def test_order_with_url_is_valid():
    ok, reason = validate_structured_cta("ORDER", "https://example.com/order")
    assert ok and reason is None


def test_shop_with_url_is_valid():
    ok, reason = validate_structured_cta("SHOP", "https://example.com/shop")
    assert ok and reason is None


def test_learn_more_with_url_is_valid():
    ok, reason = validate_structured_cta("LEARN_MORE", "https://example.com/learn")
    assert ok and reason is None


def test_sign_up_with_url_is_valid():
    ok, reason = validate_structured_cta("SIGN_UP", "https://example.com/signup")
    assert ok and reason is None


def test_call_with_no_url_is_valid():
    ok, reason = validate_structured_cta("CALL", None)
    assert ok and reason is None


def test_call_with_url_is_rejected():
    ok, reason = validate_structured_cta("CALL", "https://example.com")
    assert not ok and reason == "url_must_be_absent_for_call"


def test_non_call_without_url_is_rejected():
    ok, reason = validate_structured_cta("ORDER", None)
    assert not ok and reason == "url_required_for_action_type"


def test_unsupported_deprecated_get_offer_is_rejected():
    """GET_OFFER is not a member of `GmbPostCtaActionType` at all, so the
    API layer's Pydantic enum already rejects it with a 422 before this
    function is ever reached (see `test_gmb_post_api.py`'s API-level
    test) — this asserts the service-layer function's own defense-in-depth
    behavior if an unknown string somehow reached it directly."""
    ok, reason = validate_structured_cta("GET_OFFER", "https://example.com")
    assert not ok and reason == "invalid_action_type"


def test_invalid_url_scheme_is_rejected():
    ok, reason = validate_structured_cta("ORDER", "ftp://example.com/order")
    assert not ok and reason == "invalid_url_scheme"


def test_url_without_action_type_is_rejected():
    ok, reason = validate_structured_cta(None, "https://example.com")
    assert not ok and reason == "url_without_action_type"


def test_url_control_characters_rejected():
    ok, reason = validate_structured_cta("ORDER", "https://example.com/\x00order")
    assert not ok and reason == "control_chars"


def test_url_over_max_length_rejected():
    long_url = "https://example.com/" + ("a" * 2048)
    ok, reason = validate_structured_cta("ORDER", long_url)
    assert not ok and reason == "url_too_long"

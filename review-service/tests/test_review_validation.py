"""Unit tests for `validate_review_output` — the AI-output plausibility /
anti-hallucination gate.

Covers the bug behind "we couldn't write your review" when Step 3
(`customer_words`) is blank or very short: the overlap corpus must include
every fact `build_review_messages` actually hands the model (business name,
niche, location) — not just customer words / questionnaire answers/services
— or a review that faithfully mentions them gets wrongly rejected as
ungrounded. This must NOT weaken the guard against genuinely invented
content.
"""

from app.services.ai.input import GroundedAnswer, ReviewGenerationInput
from app.services.ai.review_validation import validate_review_output

_RATIO = 0.35  # production REVIEW_AI_MIN_INPUT_OVERLAP_RATIO


def _input(**overrides) -> ReviewGenerationInput:
    defaults = dict(
        rating=5,
        business_name="Test Salon",
        niche="Beauty Salon",
        location_name="Vashi",
        services=["Hair Cut"],
        qa=[
            GroundedAnswer(
                question_prompt="How would you rate your Hair Cut experience?",
                answer_text="Excellent",
                kind="SINGLE_SELECT",
            ),
            GroundedAnswer(
                question_prompt="How did the Hair Cut compare to what you expected?",
                answer_text="Exceeded my expectations",
                kind="SINGLE_SELECT",
            ),
        ],
        customer_words=None,
        max_chars=1200,
    )
    defaults.update(overrides)
    return ReviewGenerationInput(**defaults)


def test_blank_customer_words_with_business_facts_passes():
    """The core fix: with no customer text at all, a review grounded in the
    questionnaire answers plus business name/niche/location (facts the
    model is explicitly given) must be accepted."""
    text = (
        "Excellent haircut experience at Test Salon in Vashi. The result "
        "exceeded my expectations completely and the whole visit to this "
        "beauty salon felt professional from start to finish."
    )
    ok, reason = validate_review_output(text, _input(customer_words=None), min_overlap_ratio=_RATIO)
    assert ok, reason


def test_short_customer_words_passes():
    text = (
        "Great haircut at Test Salon in Vashi — excellent result that "
        "exceeded my expectations for this beauty salon."
    )
    ok, reason = validate_review_output(
        text, _input(customer_words="Great haircut"), min_overlap_ratio=_RATIO
    )
    assert ok, reason


def test_genuinely_fabricated_content_still_rejected():
    """Corpus expansion must not weaken the anti-hallucination guard —
    output sharing no real tokens with ANY grounded fact (business name,
    niche, location, qa, services, customer words) still fails."""
    text = (
        "Absolutely phenomenal establishment whose peerless artisans delivered "
        "transcendent luxury beyond every conceivable expectation imaginable."
    )
    ok, reason = validate_review_output(text, _input(customer_words=None), min_overlap_ratio=_RATIO)
    assert not ok
    assert reason == "low_input_overlap"


def test_too_short_still_rejected():
    ok, reason = validate_review_output("Great haircut", _input(), min_overlap_ratio=_RATIO)
    assert not ok
    assert reason == "too_short"


def test_empty_text_still_rejected():
    ok, reason = validate_review_output("", _input(), min_overlap_ratio=_RATIO)
    assert not ok
    assert reason == "empty"


def test_over_max_chars_still_rejected():
    text = "Excellent Test Salon Vashi result exceeded expectations. " * 30
    ok, reason = validate_review_output(text, _input(max_chars=50), min_overlap_ratio=_RATIO)
    assert not ok
    assert reason == "too_long"


def test_business_description_words_are_not_grounded():
    """Backstop for the business-context-vs-customer-experience rule: even
    though `business_description` is legitimate input the prompt may use
    for tone, its words (which often name services/amenities the customer
    may not have used) must NOT count toward the overlap corpus. A review
    that only mentions description content — nothing the customer actually
    selected/answered/wrote — must still be rejected as ungrounded, exactly
    like Section 5/CASE 5's unrelated-service scenario."""
    inp = _input(
        customer_words=None,
        business_description="Skyra offers premium hair coloring, styling, and spa treatments.",
    )
    text = (
        "I loved the premium hair coloring and spa treatments here, truly "
        "relaxing and luxurious from start to finish."
    )
    ok, reason = validate_review_output(text, inp, min_overlap_ratio=_RATIO)
    assert not ok
    assert reason == "low_input_overlap"

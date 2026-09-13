"""Unit tests for `validate_review_output` — the AI-output plausibility /
anti-hallucination gate.

Covers two related bugs behind "we couldn't write your review":

1. The overlap corpus must include every fact `build_review_messages`
   actually hands the model (business name, niche, location) — not just
   customer words / questionnaire answers / services — or a review that
   faithfully mentions them gets wrongly rejected as ungrounded.

2. "Your words" (`customer_words`) is optional by product design — a
   customer may submit nothing, one word ("best", "loved"), or a short
   phrase. Production evidence (real GPT-4o-mini output, real customer
   sessions) showed the 0.35 overlap ratio rejecting 100% of these: with
   so little verbatim customer material, no naturally-written review can
   lexically overlap 35% no matter how faithful it is. Below
   `_MIN_GROUNDING_TOKENS_FOR_OVERLAP_CHECK` unique customer-experience
   tokens, the ratio is skipped as not statistically meaningful — but
   every other check (empty/too_short/too_long/control_chars), and the
   overlap check itself once there IS enough material, must be unchanged.

Neither must weaken the guard against genuinely invented content when
there IS enough real material to measure against.
"""

from app.services.ai.input import GroundedAnswer, ReviewGenerationInput
from app.services.ai.review_validation import (
    _customer_experience_tokens,
    validate_review_output,
)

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


# A questionnaire/services shape thin enough, on its own, to sit below the
# grounding threshold — mirrors the real production sessions that failed
# (two short single-select answers, one selected service).
_THIN_QA = [
    GroundedAnswer(question_prompt="How was it?", answer_text="Great", kind="SINGLE_SELECT"),
    GroundedAnswer(question_prompt="Anything else?", answer_text="Loved it", kind="SINGLE_SELECT"),
]


def _thin_input(**overrides) -> ReviewGenerationInput:
    base = dict(services=["Hair Spa"], qa=_THIN_QA, customer_words=None)
    base.update(overrides)
    return _input(**base)


# A deliberately low-overlap, "could have been written about anything"
# review — used wherever a test needs output that must fail the overlap
# check IF AND ONLY IF the check actually runs.
_GENERIC_TEXT = (
    "Absolutely phenomenal establishment whose peerless artisans delivered "
    "transcendent luxury beyond every conceivable expectation imaginable."
)


# ---------------------------------------------------------------------
# customer_words optional — thin grounding must never block generation
# ---------------------------------------------------------------------


def test_empty_customer_words_does_not_fail_on_overlap():
    ok, reason = validate_review_output(
        _GENERIC_TEXT, _thin_input(customer_words=""), min_overlap_ratio=_RATIO
    )
    assert ok, reason


def test_customer_words_best_does_not_fail_on_overlap():
    ok, reason = validate_review_output(
        _GENERIC_TEXT, _thin_input(customer_words="best"), min_overlap_ratio=_RATIO
    )
    assert ok, reason


def test_customer_words_loved_does_not_fail_on_overlap():
    ok, reason = validate_review_output(
        _GENERIC_TEXT, _thin_input(customer_words="loved"), min_overlap_ratio=_RATIO
    )
    assert ok, reason


def test_customer_words_great_does_not_fail_on_overlap():
    ok, reason = validate_review_output(
        _GENERIC_TEXT, _thin_input(customer_words="great"), min_overlap_ratio=_RATIO
    )
    assert ok, reason


def test_customer_words_short_phrase_still_below_threshold_does_not_fail():
    """"great hair spa" plus the thin QA/services above still sits below
    the grounding threshold — the overlap check must still be skipped."""
    inp = _thin_input(customer_words="great hair spa")
    assert len(_customer_experience_tokens(inp)) < 8
    ok, reason = validate_review_output(_GENERIC_TEXT, inp, min_overlap_ratio=_RATIO)
    assert ok, reason


# ---------------------------------------------------------------------
# Sufficient grounding — the 0.35 overlap check still applies unchanged
# ---------------------------------------------------------------------

_SUBSTANTIAL_WORDS = (
    "The team was incredibly professional and attentive throughout my visit, "
    "and the results were exactly what I wanted"
)


def test_sufficient_customer_words_high_overlap_passes():
    inp = _input(customer_words=_SUBSTANTIAL_WORDS)
    assert len(_customer_experience_tokens(inp)) >= 8
    text = (
        "The team at Test Salon in Vashi was incredibly professional and "
        "attentive throughout my visit — the haircut results were exactly "
        "what I wanted and exceeded my expectations completely."
    )
    ok, reason = validate_review_output(text, inp, min_overlap_ratio=_RATIO)
    assert ok, reason


def test_sufficient_customer_words_low_overlap_still_fails():
    """The core anti-hallucination guard: with enough real customer
    material for the ratio to mean something, output sharing almost none
    of it must still be rejected — this is what `_MIN_GROUNDING_TOKENS_FOR_OVERLAP_CHECK`
    must NOT let through."""
    inp = _input(customer_words=_SUBSTANTIAL_WORDS)
    assert len(_customer_experience_tokens(inp)) >= 8
    ok, reason = validate_review_output(_GENERIC_TEXT, inp, min_overlap_ratio=_RATIO)
    assert not ok
    assert reason == "low_input_overlap"


# ---------------------------------------------------------------------
# Hard output checks — always enforced, regardless of grounding
# ---------------------------------------------------------------------


def test_empty_text_still_rejected():
    ok, reason = validate_review_output("", _input(), min_overlap_ratio=_RATIO)
    assert not ok
    assert reason == "empty"


def test_too_short_still_rejected():
    ok, reason = validate_review_output("Great haircut", _input(), min_overlap_ratio=_RATIO)
    assert not ok
    assert reason == "too_short"


def test_over_max_chars_still_rejected():
    text = "Excellent Test Salon Vashi result exceeded expectations. " * 30
    ok, reason = validate_review_output(text, _input(max_chars=50), min_overlap_ratio=_RATIO)
    assert not ok
    assert reason == "too_long"


def test_control_chars_still_rejected():
    text = "Excellent haircut experience at Test Salon, truly wonderful.\x00\x01"
    ok, reason = validate_review_output(text, _input(), min_overlap_ratio=_RATIO)
    assert not ok
    assert reason == "control_chars"


# ---------------------------------------------------------------------
# Business context must never count as customer-experience evidence
# ---------------------------------------------------------------------


def test_business_context_alone_is_not_customer_experience_evidence():
    """A long business_name/niche/location/areas_served must NOT push the
    grounding decision over the threshold on their own — only
    customer_words/qa/services count. Otherwise a business with a long
    name could make an empty customer_words review look "sufficiently
    grounded" when the customer said nothing at all."""
    inp = _thin_input(
        customer_words="",
        business_name="The Grand Luxury Wellness Spa And Beauty Retreat Center",
        niche="Premium Beauty And Wellness Services",
        location_name="Downtown Metropolitan Business District",
        areas_served=["North Side", "South Side", "East Side", "West Side"],
    )
    # The thin customer-experience corpus (services + thin QA, no customer
    # words) is unaffected by how much business context exists.
    assert len(_customer_experience_tokens(inp)) < 8


def test_business_description_words_are_not_grounded():
    """Backstop for the business-context-vs-customer-experience rule: even
    with ENOUGH customer-experience material for the overlap check to run,
    `business_description` words must NOT count toward the corpus. A
    review that only mentions description content — nothing the customer
    actually selected/answered/wrote — must still be rejected as
    ungrounded."""
    inp = _input(
        customer_words=_SUBSTANTIAL_WORDS,
        business_description="Skyra offers premium hair coloring, styling, and spa treatments.",
    )
    assert len(_customer_experience_tokens(inp)) >= 8
    text = (
        "I loved the premium hair coloring and spa treatments here, truly "
        "relaxing and luxurious from start to finish."
    )
    ok, reason = validate_review_output(text, inp, min_overlap_ratio=_RATIO)
    assert not ok
    assert reason == "low_input_overlap"


# ---------------------------------------------------------------------
# End-to-end thin-grounding scenarios (the exact production shape)
# ---------------------------------------------------------------------


def test_empty_customer_words_with_business_context_and_thin_qa_allows_generation():
    """The exact production shape that was failing: empty customer_words,
    two short questionnaire answers, one selected service, normal business
    context. Output need not overlap the (thin) corpus at all — the check
    is skipped, not merely lenient."""
    inp = _thin_input(customer_words="")
    ok, reason = validate_review_output(_GENERIC_TEXT, inp, min_overlap_ratio=_RATIO)
    assert ok, reason


def test_one_word_customer_words_with_business_context_allows_generation():
    inp = _thin_input(customer_words="best")
    ok, reason = validate_review_output(_GENERIC_TEXT, inp, min_overlap_ratio=_RATIO)
    assert ok, reason

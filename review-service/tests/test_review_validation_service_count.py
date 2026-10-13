"""RC-FIX-1: the overlap-check switch must not depend on how many services
were selected.

Production (2026-10-13): generation failed with VALIDATION_ERROR at 22% with
one selected service, rising to 100% at eight. Selected service NAMES were
counted as customer-supplied words, so many services crossed the 8-token
switch on catalog labels alone and thin input then faced the 0.35 overlap
check it can never meet. Service names now stay out of the switch but remain
in the overlap corpus. Pure tests — no DB, no provider.
"""

import pytest

from app.services.ai.input import GroundedAnswer, ReviewGenerationInput
from app.services.ai.review_validation import (
    REVIEW_REJECTION_REASONS,
    _MIN_GROUNDING_TOKENS_FOR_OVERLAP_CHECK,
    _customer_experience_tokens,
    validate_review_output,
)

_SERVICES = [
    "Haircut", "Hair Spa", "Beard Trim", "Head Massage", "Hair Colour", "Facial", "Manicure",
    "Pedicure", "Waxing", "Threading", "Keratin Smoothing", "Scalp Treatment", "Blow Dry",
    "Bridal Makeup", "Nail Art", "Eyebrow Shaping", "Hair Straightening", "Deep Conditioning",
    "Party Makeup", "Body Polishing",
]
assert len(_SERVICES) == 20

# Thin input: no own words, two short option-label answers (production's typical shape).
_THIN_QA = [
    GroundedAnswer(question_prompt="How was the service?", answer_text="Very good", kind="SINGLE_SELECT"),
    GroundedAnswer(question_prompt="Would you recommend us?", answer_text="Yes", kind="SINGLE_SELECT"),
]
_SUBSTANTIAL_WORDS = (
    "Priya listened carefully, explained every step of the treatment, kept checking the "
    "temperature, and finished with a relaxing scalp massage before styling."
)

# A normal, faithful review that names only two of the services.
_NATURAL_REVIEW = (
    "I had a wonderful visit at Skyra Salon in Kolkata. The haircut and hair spa were done with "
    "real care, and the staff made me feel comfortable throughout. Everything felt relaxed and "
    "unhurried, and I left feeling refreshed. I would happily recommend it to friends."
)
_UNGROUNDED = (
    "Absolutely phenomenal establishment whose peerless artisans delivered transcendent luxury "
    "beyond every conceivable expectation imaginable for discerning patrons everywhere."
)
_RATIO = 0.35


def _inp(n_services: int, *, words: str | None = None, qa=None, max_chars: int = 1200) -> ReviewGenerationInput:
    return ReviewGenerationInput(
        rating=5, business_name="Skyra Salon", niche="Salon", location_name="Kolkata", areas_served=[],
        services=_SERVICES[:n_services], qa=list(_THIN_QA if qa is None else qa), customer_words=words,
        brand_tone=None, preferred_terminology={}, emphasize=[], avoid=[], review_writing_preferences=None,
        additional_instructions=None, business_description=None, max_chars=max_chars, staff_name=None,
    )


@pytest.mark.parametrize("n", [1, 3, 5, 9, 10, 20])
def test_thin_input_never_activates_the_overlap_check_because_of_service_count(n):
    tokens = _customer_experience_tokens(_inp(n))
    assert len(tokens) < _MIN_GROUNDING_TOKENS_FOR_OVERLAP_CHECK
    # ...and the count does not move with the number of services at all.
    assert tokens == _customer_experience_tokens(_inp(1))


@pytest.mark.parametrize("n", [1, 3, 5, 9, 10, 20])
def test_a_normal_faithful_review_passes_with_thin_input_at_any_service_count(n):
    assert validate_review_output(_NATURAL_REVIEW, _inp(n), min_overlap_ratio=_RATIO) == (True, None)


@pytest.mark.parametrize("n", [1, 10])
def test_substantial_written_input_still_rejects_low_overlap(n):
    inp = _inp(n, words=_SUBSTANTIAL_WORDS)
    assert len(_customer_experience_tokens(inp)) >= _MIN_GROUNDING_TOKENS_FOR_OVERLAP_CHECK
    assert validate_review_output(_UNGROUNDED, inp, min_overlap_ratio=_RATIO) == (False, "low_input_overlap")


def test_selected_service_names_still_count_toward_overlap_when_the_check_is_active():
    # Substantial words activate the check; the review is built from SERVICE names plus filler.
    inp = _inp(10, words=_SUBSTANTIAL_WORDS)
    review = (
        "Haircut, beard trim, head massage, facial, manicure, pedicure, waxing and threading — "
        "all done properly here."
    )
    assert validate_review_output(review, inp, min_overlap_ratio=_RATIO) == (True, None)
    # The same review against a selection WITHOUT those services fails the same check, so the pass
    # above is credit from the selected service names, not a skipped check.
    assert validate_review_output(review, _inp(1, words=_SUBSTANTIAL_WORDS), min_overlap_ratio=_RATIO) == (
        False, "low_input_overlap",
    )


@pytest.mark.parametrize("n", [1, 10, 20])
@pytest.mark.parametrize(
    "text,reason",
    [
        ("", "empty"),
        ("Great place.", "too_short"),
        ("A" * 1201, "too_long"),
        ("A lovely visit with great care\x07 throughout the session.", "control_chars"),
    ],
)
def test_hard_checks_apply_at_every_service_count(n, text, reason):
    assert validate_review_output(text, _inp(n), min_overlap_ratio=_RATIO) == (False, reason)


def test_business_context_and_services_are_not_customer_supplied_evidence():
    # Only customer_words and answers count toward the switch.
    inp = _inp(20, qa=[])
    assert _customer_experience_tokens(inp) == set()


def test_rejection_reason_allowlist_matches_the_validator():
    assert REVIEW_REJECTION_REASONS == {"empty", "too_short", "too_long", "control_chars", "low_input_overlap"}

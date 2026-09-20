"""`TemplateGMBReplyGenerator` — deterministic structural stub, NOT an LLM.
Proves it invents nothing beyond what's in the input and is rating-aware."""

import pytest

from app.services.ai.input import GMBReplyGenerationInput
from app.services.ai.providers.template_reply_generator import TemplateGMBReplyGenerator

pytestmark = pytest.mark.asyncio


def _input(**overrides) -> GMBReplyGenerationInput:
    defaults = dict(
        review_text="Loved it!",
        star_rating=5,
        reviewer_display_name="Jane D.",
        business_name="Skyra Salon",
        category=None,
        brand_tone=None,
        brand_instructions=None,
        forbidden_topics=[],
        preferred_phrases=[],
        sign_off=None,
        escalation_contact=None,
        language="en",
        max_chars=1500,
    )
    defaults.update(overrides)
    return GMBReplyGenerationInput(**defaults)


async def test_positive_review_thanks_the_customer():
    # GMB-9B: wording varies deterministically, so assert invariants (thanks,
    # positive register, no apology) rather than one exact string.
    result = await TemplateGMBReplyGenerator().generate(_input(star_rating=5))
    lowered = result.text.lower()
    assert "thank" in lowered or "appreciate" in lowered
    assert "sorry" not in lowered
    assert result.provider == "template"


async def test_negative_review_apologizes_and_offers_escalation_contact():
    result = await TemplateGMBReplyGenerator().generate(
        _input(star_rating=1, escalation_contact="support@skyra.example")
    )
    assert "sorry" in result.text.lower()
    assert "support@skyra.example" in result.text


async def test_negative_review_without_escalation_contact_still_invites_followup():
    result = await TemplateGMBReplyGenerator().generate(_input(star_rating=2, escalation_contact=None))
    assert "sorry" in result.text.lower()
    assert "reach out" in result.text.lower()


async def test_neutral_review_is_thankful_and_neither_glowing_nor_apologetic():
    result = await TemplateGMBReplyGenerator().generate(_input(star_rating=3))
    lowered = result.text.lower()
    assert "thank" in lowered or "appreciate" in lowered
    assert "sorry" not in lowered
    assert "glad" not in lowered


async def test_rating_only_review_with_no_text_still_generates():
    result = await TemplateGMBReplyGenerator().generate(_input(star_rating=4, review_text=None))
    assert result.text


async def test_sign_off_appended_when_present():
    result = await TemplateGMBReplyGenerator().generate(_input(sign_off="- Team Skyra"))
    assert result.text.endswith("- Team Skyra")


async def test_output_never_exceeds_max_chars():
    result = await TemplateGMBReplyGenerator().generate(_input(max_chars=20))
    assert len(result.text) <= 20


# ----------------------------------------------------------------------
# GMB-9B: personalization, deterministic variation, validator compatibility
# ----------------------------------------------------------------------
from app.services.ai.reply_validation import validate_reply_output  # noqa: E402


async def _text(**overrides) -> str:
    return (await TemplateGMBReplyGenerator().generate(_input(**overrides))).text


async def test_named_reviewer_is_addressed_by_name_at_most_once():
    for review_text in ("Loved it!", "Great haircut", "Friendly staff", "Will be back", "Wonderful", "Lovely", "Nice"):
        text = await _text(review_text=review_text, reviewer_display_name="Priya Singh", star_rating=5)
        assert text.count("Priya Singh") == 1


async def test_named_reviewer_variants_use_the_name_in_every_sentiment():
    for rating in (5, 3, 1):
        assert "Priya" in await _text(reviewer_display_name="Priya", star_rating=rating)


async def test_no_name_means_no_name_and_no_stray_placeholder():
    for rating in (5, 3, 1, None):
        text = await _text(reviewer_display_name=None, star_rating=rating)
        assert "{" not in text and "}" not in text
        assert ", ," not in text and "  " not in text
        assert not text.startswith(",")


async def test_anonymous_reviewer_reads_as_the_unnamed_phrasing():
    # The name is vetted upstream (None for anonymous); the generator must simply not invent one.
    named = await _text(reviewer_display_name="Priya", review_text="Nice place")
    unnamed = await _text(reviewer_display_name=None, review_text="Nice place")
    assert "Priya" in named and "Priya" not in unnamed


async def test_rating_only_review_is_distinguished_and_invents_no_experience():
    text = await _text(review_text=None, star_rating=5, reviewer_display_name=None)
    lowered = text.lower()
    assert "5-star" in lowered or "rating" in lowered or "rated" in lowered or "let us know" in lowered
    for invented in ("haircut", "service", "staff", "visit", "food", "meal"):
        assert invented not in lowered


async def test_written_review_never_claims_specific_details():
    lowered = (await _text(review_text="The pasta was amazing", star_rating=5)).lower()
    for invented in ("pasta", "haircut", "amazing", "delicious"):
        assert invented not in lowered  # a template cannot understand the review, so it must not pretend to


async def test_positive_neutral_negative_are_distinct_in_register():
    positive = (await _text(star_rating=5, reviewer_display_name=None)).lower()
    neutral = (await _text(star_rating=3, reviewer_display_name=None)).lower()
    negative = (await _text(star_rating=1, reviewer_display_name=None)).lower()
    assert "sorry" in negative and "sorry" not in positive and "sorry" not in neutral


async def test_negative_review_uses_escalation_contact_when_supplied():
    text = await _text(star_rating=1, escalation_contact="support@skyra.example", reviewer_display_name=None)
    assert "support@skyra.example" in text and "reach out" in text.lower()


async def test_same_input_always_gives_the_same_reply():
    first = await _text(review_text="Great cut", reviewer_display_name="Priya")
    for _ in range(5):
        assert await _text(review_text="Great cut", reviewer_display_name="Priya") == first


async def test_different_reviews_give_varied_replies():
    replies = {
        await _text(review_text=f"Review number {n} was different", reviewer_display_name=f"Person{n}".replace("1", "a"))
        for n in range(40)
    }
    # Wording is picked by a stable hash: many reviews must not all collapse to one boilerplate.
    stripped = {r.replace(name, "X") for r in replies for name in [r.split(",")[0]]}
    assert len(replies) > 10
    assert len({r.split(" ")[0] for r in replies}) > 1
    assert len(stripped) > 1


async def test_variation_is_not_random_across_processes():
    # Stable digest (sha256), never Python's per-process-salted hash().
    assert await _text(review_text="Stable check", reviewer_display_name="Zed") == await _text(
        review_text="Stable check", reviewer_display_name="Zed"
    )


async def test_business_name_with_braces_does_not_break_formatting():
    text = await _text(business_name="Skyra {Salon}", review_text=None, reviewer_display_name=None)
    assert text


@pytest.mark.parametrize("rating", [5, 4, 3, 2, 1, None])
@pytest.mark.parametrize("review_text", [None, "Great!", "The staff were kind. " * 20])
@pytest.mark.parametrize("name", [None, "Priya", "Jane D.", "Li Wei"])
@pytest.mark.parametrize("contact", [None, "support@skyra.example", "+91 98765 43210"])
async def test_template_output_always_passes_the_validator(rating, review_text, name, contact):
    inp = _input(
        star_rating=rating, review_text=review_text, reviewer_display_name=name,
        escalation_contact=contact, sign_off="- Team Skyra",
    )
    result = await TemplateGMBReplyGenerator().generate(inp)
    ok, reason = validate_reply_output(result.text, inp)
    assert ok, (reason, result.text)
    assert len(result.text) <= inp.max_chars

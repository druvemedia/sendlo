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


async def test_positive_review_thanks_and_invites_return():
    result = await TemplateGMBReplyGenerator().generate(_input(star_rating=5))
    assert "thank" in result.text.lower()
    assert "skyra salon" in result.text.lower()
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


async def test_neutral_review_uses_neutral_opener():
    result = await TemplateGMBReplyGenerator().generate(_input(star_rating=3))
    assert "thank you for taking the time" in result.text.lower()


async def test_rating_only_review_with_no_text_still_generates():
    result = await TemplateGMBReplyGenerator().generate(_input(star_rating=4, review_text=None))
    assert result.text


async def test_sign_off_appended_when_present():
    result = await TemplateGMBReplyGenerator().generate(_input(sign_off="- Team Skyra"))
    assert result.text.endswith("- Team Skyra")


async def test_output_never_exceeds_max_chars():
    result = await TemplateGMBReplyGenerator().generate(_input(max_chars=20))
    assert len(result.text) <= 20

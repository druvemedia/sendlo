"""`TemplateGMBPostGenerator` — deterministic structural stub, NOT an LLM.
Proves it invents nothing beyond what's in the input and is post-type-aware."""

import pytest

from app.models.enums import GmbPostType
from app.services.ai.post_input import GMBPostGenerationInput
from app.services.ai.providers.template_post_generator import TemplateGMBPostGenerator

pytestmark = pytest.mark.asyncio


def _input(**overrides) -> GMBPostGenerationInput:
    defaults = dict(
        post_type=GmbPostType.UPDATE,
        business_name="Skyra Salon",
        category=None,
        description=None,
        brand_tone=None,
        brand_instructions=None,
        forbidden_topics=[],
        preferred_phrases=[],
        sign_off=None,
        language="en",
        topic="New winter menu",
        details=None,
        cta_text=None,
        offer_details=None,
        event_details=None,
        max_chars=1500,
    )
    defaults.update(overrides)
    return GMBPostGenerationInput(**defaults)


async def test_update_post_uses_topic():
    result = await TemplateGMBPostGenerator().generate(_input(post_type=GmbPostType.UPDATE, topic="New winter menu"))
    assert "new winter menu" in result.body.lower()
    assert result.provider == "template"


async def test_update_post_without_topic_uses_generic_opener():
    result = await TemplateGMBPostGenerator().generate(_input(post_type=GmbPostType.UPDATE, topic=None))
    assert "update from skyra salon" in result.body.lower()


async def test_offer_post_uses_offer_details_only():
    result = await TemplateGMBPostGenerator().generate(
        _input(post_type=GmbPostType.OFFER, offer_details="20% off all haircuts until Friday", topic="ignored topic")
    )
    assert "20% off all haircuts until friday" in result.body.lower()
    assert "ignored topic" not in result.body.lower()


async def test_event_post_uses_event_details_only():
    result = await TemplateGMBPostGenerator().generate(
        _input(post_type=GmbPostType.EVENT, event_details="Open house Dec 5th, 10am-2pm")
    )
    assert "open house dec 5th" in result.body.lower()


async def test_details_appended_when_present():
    result = await TemplateGMBPostGenerator().generate(_input(details="We added three new treatments."))
    assert "we added three new treatments." in result.body.lower()


async def test_sign_off_appended_when_present():
    result = await TemplateGMBPostGenerator().generate(_input(sign_off="- Team Skyra"))
    assert result.body.endswith("- Team Skyra")


async def test_cta_text_echoed_unchanged():
    result = await TemplateGMBPostGenerator().generate(_input(cta_text="Book Now"))
    assert result.cta_text == "Book Now"


async def test_title_echoes_topic():
    result = await TemplateGMBPostGenerator().generate(_input(topic="New winter menu"))
    assert result.title == "New winter menu"


async def test_output_never_exceeds_max_chars():
    result = await TemplateGMBPostGenerator().generate(_input(max_chars=20))
    assert len(result.body) <= 20

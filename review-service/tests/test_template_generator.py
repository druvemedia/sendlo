"""Unit tests for `TemplateQuestionnaireGenerator` (RC-2 AI structural stub).

Covers the redundant-question removal: Step 3 of the public flow already
asks the customer for free text, so the generator's questionnaire must
stop appending its own "in your own words" TEXT question — three
structured questions only.
"""

import pytest

from app.models.enums import QuestionKind
from app.services.ai.providers.template_generator import TemplateQuestionnaireGenerator
from app.services.ai.questionnaire_input import QuestionnaireGenerationInput

pytestmark = pytest.mark.asyncio


def _input(**overrides) -> QuestionnaireGenerationInput:
    defaults = dict(
        service_name="Hair Cut",
        service_slug="hair-cut",
        business_name="Test Salon",
    )
    defaults.update(overrides)
    return QuestionnaireGenerationInput(**defaults)


async def test_generates_exactly_three_structured_questions():
    result = await TemplateQuestionnaireGenerator().generate(_input())
    assert len(result.questions) == 3


async def test_no_free_text_question_generated():
    result = await TemplateQuestionnaireGenerator().generate(_input())
    assert all(q.kind != QuestionKind.TEXT.value for q in result.questions)


async def test_rating_and_expectation_questions_are_required():
    result = await TemplateQuestionnaireGenerator().generate(_input())
    rating, expectation, standout = result.questions
    assert rating.required is True
    assert expectation.required is True


async def test_standout_question_required_flag_is_unchanged():
    """Q3 ("what stood out") must stay optional — only the redundant Q4
    free-text question was removed, nothing else about the requiredness of
    the remaining questions changes."""
    result = await TemplateQuestionnaireGenerator().generate(_input())
    _, _, standout = result.questions
    assert standout.required is False


async def test_service_name_interpolated_into_all_prompts():
    result = await TemplateQuestionnaireGenerator().generate(_input(service_name="Hair Cut"))
    assert all("Hair Cut" in q.prompt for q in result.questions)

"""Unit tests for `build_review_messages` — verifies the prompt structurally
and textually separates CUSTOMER EXPERIENCE (what the customer actually did)
from BUSINESS CONTEXT (background facts) and STYLE guidance, and that the
non-fabrication rule is present. This is the semantic half of the
business-context grounding fix; `test_review_validation.py` covers the
lexical (anti-hallucination corpus) half.
"""

import json

from app.services.ai.input import GroundedAnswer, ReviewGenerationInput
from app.services.ai.prompts import build_review_messages


def _json_object_after(text: str, marker: str) -> dict:
    """Parse the first JSON object appearing after `marker` in `text`.
    Uses `raw_decode` (not brace-index slicing) since these objects contain
    nested braces (e.g. `questionnaire_answers`)."""
    start = text.index("{", text.index(marker))
    obj, _ = json.JSONDecoder().raw_decode(text, start)
    return obj


def _input(**overrides) -> ReviewGenerationInput:
    defaults = dict(
        rating=5,
        business_name="Skyra Unisex Salon",
        niche="Hair Salon",
        location_name="Vashi",
        areas_served=["Navi Mumbai"],
        services=["Hair Cut"],
        qa=[
            GroundedAnswer("How would you rate your Hair Cut experience?", "Excellent", "SINGLE_SELECT"),
            GroundedAnswer("How did the Hair Cut compare to what you expected?", "Exceeded my expectations", "SINGLE_SELECT"),
        ],
        customer_words="Great haircut",
        business_description="Skyra offers premium hair coloring, styling, and spa treatments.",
    )
    defaults.update(overrides)
    return ReviewGenerationInput(**defaults)


def test_system_prompt_distinguishes_customer_experience_from_business_context():
    system, _ = build_review_messages(_input())
    assert "CUSTOMER EXPERIENCE" in system
    assert "BUSINESS CONTEXT" in system
    assert "not something the customer experienced" in system or "NOT something the customer experienced" in system


def test_system_prompt_forbids_converting_business_context_into_experience_claim():
    system, _ = build_review_messages(_input())
    assert "never" in system.lower() and "customer experienced" in system.lower()


def test_user_message_separates_customer_experience_and_business_context_objects():
    _, user = build_review_messages(_input())
    ce_idx = user.index("CUSTOMER EXPERIENCE")
    bc_idx = user.index("BUSINESS CONTEXT")
    style_idx = user.index("STYLE GUIDANCE")
    assert ce_idx < bc_idx < style_idx

    ce_json = _json_object_after(user, "CUSTOMER EXPERIENCE")
    assert ce_json["star_rating"] == 5
    assert ce_json["services"] == ["Hair Cut"]
    assert ce_json["customer_own_words"] == "Great haircut"
    assert "business_name" not in ce_json
    assert "business_description" not in ce_json

    bc_json = _json_object_after(user, "BUSINESS CONTEXT")
    assert bc_json["business_name"] == "Skyra Unisex Salon"
    assert bc_json["business_category"] == "Hair Salon"
    assert bc_json["location_name"] == "Vashi"
    assert bc_json["areas_served"] == ["Navi Mumbai"]
    assert "star_rating" not in bc_json
    assert "business_description" not in bc_json


def test_business_description_is_style_only_never_customer_experience_or_business_context():
    """The description commonly names services the customer may not have
    used (e.g. "premium hair coloring" when they got a haircut) — it must
    only ever appear as style/tone color, never as an assertable fact."""
    _, user = build_review_messages(_input())
    style_json = _json_object_after(user, "STYLE GUIDANCE")
    assert style_json["business_description"] == "Skyra offers premium hair coloring, styling, and spa treatments."


def test_no_business_description_omits_the_key():
    _, user = build_review_messages(_input(business_description=None))
    style_json = _json_object_after(user, "STYLE GUIDANCE")
    assert "business_description" not in style_json


def test_blank_customer_words_still_produces_valid_customer_experience_object():
    _, user = build_review_messages(_input(customer_words=None))
    ce_json = _json_object_after(user, "CUSTOMER EXPERIENCE")
    assert ce_json["customer_own_words"] == ""
    assert len(ce_json["questionnaire_answers"]) == 2

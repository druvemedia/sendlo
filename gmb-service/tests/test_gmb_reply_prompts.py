"""Unit tests for `build_reply_messages` — verifies the prompt structurally
separates CUSTOMER REVIEW (what the customer actually said) from BUSINESS
CONTEXT (background facts) and STYLE guidance, and that the
non-fabrication / no-AI-disclosure / no-fake-commitment rules are present.
"""

import json

from app.services.ai.input import GMBReplyGenerationInput
from app.services.ai.prompts import build_reply_messages


def _json_object_after(text: str, marker: str) -> dict:
    start = text.index("{", text.index(marker))
    obj, _ = json.JSONDecoder().raw_decode(text, start)
    return obj


def _input(**overrides) -> GMBReplyGenerationInput:
    defaults = dict(
        review_text="Loved the haircut, very friendly staff!",
        star_rating=5,
        reviewer_display_name="Jane D.",
        business_name="Skyra Unisex Salon",
        category="Hair Salon",
        brand_tone="warm and professional",
        brand_instructions="Always thank the customer by first name if given.",
        forbidden_topics=["politics"],
        preferred_phrases=["Team Skyra"],
        sign_off="- Team Skyra",
        escalation_contact=None,
        language="en",
        max_chars=1500,
    )
    defaults.update(overrides)
    return GMBReplyGenerationInput(**defaults)


def test_system_prompt_distinguishes_customer_review_from_business_context():
    system, _ = build_reply_messages(_input())
    assert "CUSTOMER REVIEW" in system
    assert "BUSINESS CONTEXT" in system


def test_system_prompt_forbids_fabricated_business_facts():
    system, _ = build_reply_messages(_input())
    lowered = system.lower()
    for term in ("services", "prices", "discounts", "staff names", "operating hours", "policies", "locations", "products"):
        assert term in lowered


def test_system_prompt_forbids_ai_self_disclosure():
    system, _ = build_reply_messages(_input())
    assert "ai" in system.lower()
    assert "reveal" in system.lower() or "never reveal" in system.lower()


def test_system_prompt_forbids_fabricated_commitments():
    system, _ = build_reply_messages(_input())
    lowered = system.lower()
    assert "promise" in lowered
    assert "escalation contact" in lowered


def test_system_prompt_covers_positive_negative_neutral_tone_guidance():
    system, _ = build_reply_messages(_input())
    lowered = system.lower()
    assert "positive review" in lowered
    assert "negative or critical review" in lowered
    assert "neutral or mixed review" in lowered


def test_user_message_separates_review_context_and_style_objects():
    _, user = build_reply_messages(_input())
    review_idx = user.index("CUSTOMER REVIEW")
    context_idx = user.index("BUSINESS CONTEXT")
    style_idx = user.index("STYLE GUIDANCE")
    assert review_idx < context_idx < style_idx

    review_json = _json_object_after(user, "CUSTOMER REVIEW")
    assert review_json["review_text"] == "Loved the haircut, very friendly staff!"
    assert review_json["star_rating"] == 5
    assert review_json["reviewer_display_name"] == "Jane D."
    assert "business_name" not in review_json

    context_json = _json_object_after(user, "BUSINESS CONTEXT")
    assert context_json["business_name"] == "Skyra Unisex Salon"
    assert context_json["business_category"] == "Hair Salon"
    assert "star_rating" not in context_json

    style_json = _json_object_after(user, "STYLE GUIDANCE")
    assert style_json["tone"] == "warm and professional"
    assert style_json["forbidden_topics"] == ["politics"]
    assert style_json["preferred_phrases"] == ["Team Skyra"]
    assert style_json["sign_off"] == "- Team Skyra"


def test_missing_reviewer_name_omits_the_key():
    _, user = build_reply_messages(_input(reviewer_display_name=None))
    review_json = _json_object_after(user, "CUSTOMER REVIEW")
    assert "reviewer_display_name" not in review_json


def test_escalation_contact_included_only_when_present():
    _, user = build_reply_messages(_input(escalation_contact="support@skyra.example"))
    context_json = _json_object_after(user, "BUSINESS CONTEXT")
    assert context_json["escalation_contact"] == "support@skyra.example"

    _, user_without = build_reply_messages(_input(escalation_contact=None))
    context_json_without = _json_object_after(user_without, "BUSINESS CONTEXT")
    assert "escalation_contact" not in context_json_without


def test_blank_review_text_still_produces_valid_review_object():
    _, user = build_reply_messages(_input(review_text=None))
    review_json = _json_object_after(user, "CUSTOMER REVIEW")
    assert review_json["review_text"] == ""

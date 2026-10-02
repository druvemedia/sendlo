"""Unit tests for `build_post_messages`/`post_json_schema` — verifies the
prompt structurally separates BUSINESS CONTEXT from THIS POST, and that
the non-fabrication / no-AI-disclosure rules are present.
"""

import json

from app.models.enums import GmbPostType
from app.services.ai.post_input import GMBPostGenerationInput
from app.services.ai.post_prompts import build_post_messages, post_json_schema


def _json_object_after(text: str, marker: str) -> dict:
    start = text.index("{", text.index(marker))
    obj, _ = json.JSONDecoder().raw_decode(text, start)
    return obj


def _input(**overrides) -> GMBPostGenerationInput:
    defaults = dict(
        post_type=GmbPostType.UPDATE,
        business_name="Skyra Unisex Salon",
        category="Hair Salon",
        description="A full-service hair and beauty salon.",
        brand_tone="warm and professional",
        brand_instructions="Always sound upbeat.",
        forbidden_topics=["politics"],
        preferred_phrases=["Team Skyra"],
        sign_off="- Team Skyra",
        language="en",
        topic="New winter treatments",
        details="We just added three new hair treatments for the winter season.",
        cta_text="Book Now",
        offer_details=None,
        event_details=None,
        max_chars=1500,
    )
    defaults.update(overrides)
    return GMBPostGenerationInput(**defaults)


def test_json_schema_is_strict_and_covers_title_body_cta():
    schema = post_json_schema()
    assert schema["additionalProperties"] is False
    # GMB-12G-1: `topic_fit` is required too (strict structured output needs every property required).
    assert set(schema["required"]) == {"title", "body", "cta_text", "topic_fit"}
    assert schema["properties"]["topic_fit"] == {"type": "string", "enum": ["related", "unrelated"]}
    assert schema["properties"]["body"]["type"] == "string"
    assert schema["properties"]["title"]["type"] == ["string", "null"]
    assert schema["properties"]["cta_text"]["type"] == ["string", "null"]


def test_system_prompt_distinguishes_business_context_from_this_post():
    system, _ = build_post_messages(_input())
    assert "BUSINESS CONTEXT" in system
    assert "THIS POST" in system


def test_system_prompt_forbids_fabricated_facts():
    system, _ = build_post_messages(_input())
    lowered = system.lower()
    for term in ("discounts", "prices", "dates", "times", "contact details", "staff names", "guarantees", "certifications"):
        assert term in lowered


def test_system_prompt_forbids_ai_self_disclosure():
    system, _ = build_post_messages(_input())
    assert "ai" in system.lower()
    assert "never reveal" in system.lower()


def test_system_prompt_forbids_fake_urgency_and_misleading_claims():
    system, _ = build_post_messages(_input())
    lowered = system.lower()
    assert "urgency" in lowered
    assert "misleading" in lowered


def test_system_prompt_requires_json_only_output():
    system, _ = build_post_messages(_input())
    assert "return only json" in system.lower()


def test_user_message_separates_context_and_post_objects():
    _, user = build_post_messages(_input())
    ctx_idx = user.index("BUSINESS CONTEXT")
    post_idx = user.index("THIS POST")
    style_idx = user.index("STYLE GUIDANCE")
    assert ctx_idx < post_idx < style_idx

    ctx_json = _json_object_after(user, "BUSINESS CONTEXT")
    assert ctx_json["business_name"] == "Skyra Unisex Salon"
    assert ctx_json["description"] == "A full-service hair and beauty salon."
    assert "post_type" not in ctx_json

    post_json = _json_object_after(user, "THIS POST")
    assert post_json["post_type"] == "UPDATE"
    assert post_json["topic"] == "New winter treatments"
    assert post_json["requested_cta"] == "Book Now"
    assert "business_name" not in post_json


def test_offer_details_appear_only_for_offer_posts():
    inp = _input(post_type=GmbPostType.OFFER, offer_details="20% off all haircuts until Friday")
    _, user = build_post_messages(inp)
    post_json = _json_object_after(user, "THIS POST")
    assert post_json["offer_details"] == "20% off all haircuts until Friday"
    assert post_json["post_type"] == "OFFER"


def test_event_details_appear_only_for_event_posts():
    inp = _input(post_type=GmbPostType.EVENT, event_details="Open house on Dec 5th, 10am-2pm")
    _, user = build_post_messages(inp)
    post_json = _json_object_after(user, "THIS POST")
    assert post_json["event_details"] == "Open house on Dec 5th, 10am-2pm"


def test_no_topic_or_details_omits_the_keys():
    inp = _input(topic=None, details=None, cta_text=None)
    _, user = build_post_messages(inp)
    post_json = _json_object_after(user, "THIS POST")
    assert "topic" not in post_json
    assert "details" not in post_json
    assert "requested_cta" not in post_json

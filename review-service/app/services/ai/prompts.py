"""AI-1: prompt construction from the existing provider-neutral domain
inputs. Lives inside the anti-corruption boundary (`app/services/ai/`) but
NOT in `providers/` — prompts are Sendlo's, not any SDK's.

Business rules and grounding rules are enforced HERE, above the provider
adapter. The adapter only transports the messages. Grounding is not left
to the model's goodwill: the system prompt states the constraints, and the
service's own output validation (`review_validation` / catalog validation)
is the enforcement backstop.
"""

from __future__ import annotations

import json

from app.services.ai.input import ReviewGenerationInput
from app.services.ai.questionnaire_input import QuestionnaireGenerationInput

# ----------------------------------------------------------------------
# Review generation
# ----------------------------------------------------------------------
_REVIEW_SYSTEM = (
    "You write a short, natural first-person customer review, in English, for a "
    "local business. You are given a set of grounded facts and some style "
    "guidance.\n"
    "\n"
    "HARD RULES — never break these:\n"
    "- Assert ONLY facts present in the supplied input: the star rating, the "
    "service names, the questionnaire answers, and the customer's own words. "
    "Everything else is style guidance and never a fact.\n"
    "- Never invent or imply services, staff names, prices, discounts, "
    "outcomes, amenities, treatments, products, guarantees, locations, or any "
    "business claim that is not in the input.\n"
    "- Do not change the sentiment implied by the rating and the customer's "
    "words. Do not exaggerate.\n"
    "- Do not keyword-stuff, do not add hashtags, do not add contact details "
    "or URLs, do not address the reader as 'you'.\n"
    "- Write plain prose. No markdown, no headings, no bullet points, no "
    "emoji.\n"
    "- Respect the maximum length given below. Return ONLY the review text."
)


def build_review_messages(inp: ReviewGenerationInput) -> tuple[str, str]:
    """Returns (system, user)."""
    facts: dict = {
        "star_rating": inp.rating,
        "business_name": inp.business_name,
        "services": list(inp.services),
        "questionnaire_answers": [
            {"question": a.question_prompt, "answer": a.answer_text} for a in inp.qa
        ],
        "customer_own_words": inp.customer_words or "",
        "max_review_length_chars": inp.max_chars,
    }
    if inp.niche:
        facts["business_category"] = inp.niche
    if inp.location_name:
        facts["location_name"] = inp.location_name
    if inp.areas_served:
        facts["areas_served"] = list(inp.areas_served)

    style: dict = {}
    if inp.brand_tone:
        style["tone"] = inp.brand_tone
    if inp.preferred_terminology:
        style["preferred_terminology"] = dict(inp.preferred_terminology)
    if inp.emphasize:
        style["may_emphasise"] = list(inp.emphasize)
    if inp.avoid:
        style["avoid_mentioning"] = list(inp.avoid)
    if inp.review_writing_preferences:
        style["writing_preferences"] = inp.review_writing_preferences
    if inp.additional_instructions:
        style["additional_instructions"] = inp.additional_instructions

    user = (
        "GROUNDED FACTS (the only things you may assert):\n"
        + json.dumps(facts, ensure_ascii=False, indent=2)
        + "\n\nSTYLE GUIDANCE (never a fact):\n"
        + json.dumps(style, ensure_ascii=False, indent=2)
        + "\n\nWrite the review now."
    )
    return _REVIEW_SYSTEM, user


# ----------------------------------------------------------------------
# Questionnaire draft generation
# ----------------------------------------------------------------------
_QUESTIONNAIRE_SYSTEM = (
    "You draft a short post-visit questionnaire for one service at a local "
    "business. The questions are shown to customers who rated the business "
    "4-5 stars, to gather specifics for a review.\n"
    "\n"
    "HARD RULES:\n"
    "- Questions must be generic and answerable by any customer of this "
    "service. Never invent specific staff names, prices, package names, or "
    "facts about the business.\n"
    "- Each question is SINGLE_SELECT, MULTI_SELECT, or TEXT.\n"
    "- SINGLE_SELECT and MULTI_SELECT questions have 2-6 short options. TEXT "
    "questions have no options and may set max_length.\n"
    "- Keep prompts under ~120 characters. No duplicate prompts.\n"
    "- Return ONLY JSON matching the provided schema — no prose, no markdown."
)

_QUESTIONNAIRE_JSON_SCHEMA: dict = {
    "type": "object",
    "additionalProperties": False,
    "required": ["questions"],
    "properties": {
        "questions": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                # OpenAI strict structured output requires EVERY key in
                # `properties` to appear in `required`. `max_length` is
                # nullable (`["integer", "null"]`) — the model emits `null`
                # for SINGLE_SELECT / MULTI_SELECT and for TEXT questions
                # with no explicit limit; downstream normalisation already
                # treats a null/absent `max_length` as "unset".
                "required": ["kind", "prompt", "required", "max_length", "options"],
                "properties": {
                    "kind": {"type": "string", "enum": ["SINGLE_SELECT", "MULTI_SELECT", "TEXT"]},
                    "prompt": {"type": "string"},
                    "required": {"type": "boolean"},
                    "max_length": {"type": ["integer", "null"]},
                    "options": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["value", "label"],
                            "properties": {
                                "value": {"type": "string"},
                                "label": {"type": "string"},
                            },
                        },
                    },
                },
            },
        }
    },
}


def questionnaire_json_schema() -> dict:
    return _QUESTIONNAIRE_JSON_SCHEMA


def build_questionnaire_messages(inp: QuestionnaireGenerationInput) -> tuple[str, str]:
    payload: dict = {
        "service_name": inp.service_name,
        "max_questions": inp.max_questions,
    }
    for key, value in (
        ("business_name", inp.business_name),
        ("business_category", inp.niche),
        ("business_description", inp.business_description),
        ("location_name", inp.location_name),
        ("areas_served", list(inp.areas_served) if inp.areas_served else None),
        ("tone", inp.brand_tone),
        ("preferred_terminology", dict(inp.preferred_terminology) if inp.preferred_terminology else None),
        ("emphasise", list(inp.emphasize) if inp.emphasize else None),
        ("avoid", list(inp.avoid) if inp.avoid else None),
        ("writing_preferences", inp.review_writing_preferences),
        ("additional_instructions", inp.additional_instructions),
        ("objective", inp.objective),
    ):
        if value:
            payload[key] = value

    user = (
        "Draft the questionnaire for this service and context:\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
        + f"\n\nReturn at most {inp.max_questions} questions as JSON matching the schema."
    )
    return _QUESTIONNAIRE_SYSTEM, user

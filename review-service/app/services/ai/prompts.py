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
    "local business. You are given CUSTOMER EXPERIENCE facts, BUSINESS CONTEXT "
    "facts, and some style guidance.\n"
    "\n"
    "HARD RULES — never break these:\n"
    "- CUSTOMER EXPERIENCE is the only source of what actually happened: the "
    "star rating, the service(s) the customer selected, the questionnaire "
    "answers, and the customer's own words. Only these may be described as "
    "something the customer personally experienced, used, or received.\n"
    "- BUSINESS CONTEXT (business name, category/niche, location, areas "
    "served) is legitimate background you may use to identify the business "
    "naturally, use the right terminology, and add specific (non-generic) "
    "color. It is NOT something the customer experienced. Never convert a "
    "business-context fact into a claim about what the customer personally "
    "did, used, received, or was told — in particular, never say the "
    "customer experienced a service, product, amenity, or staff member "
    "that appears only in business context and not in CUSTOMER EXPERIENCE.\n"
    "- Never invent or imply services, staff names, prices, discounts, "
    "outcomes, amenities, treatments, products, guarantees, or any other "
    "business claim that is not present in CUSTOMER EXPERIENCE.\n"
    "- Do not change the sentiment implied by the rating and the customer's "
    "words. Do not exaggerate.\n"
    "- Do not keyword-stuff, do not add hashtags, do not add contact details "
    "or URLs, do not address the reader as 'you'. Do not write like an "
    "advertisement — use business context sparingly, only where it makes the "
    "review read more naturally and specifically.\n"
    "- Write plain prose. No markdown, no headings, no bullet points, no "
    "emoji.\n"
    "- Respect the maximum length given below. Return ONLY the review text.\n"
    "\n"
    "SOUND LIKE A REAL CUSTOMER, NOT AN AD OR A CHATBOT:\n"
    "- The test is: would an ordinary customer actually type this? Not: is "
    "this beautifully written. Plain, slightly imperfect phrasing beats "
    "polished marketing copy.\n"
    "- Avoid generic praise clichés unless the customer's own words actually "
    "use that idea — things like 'absolutely wonderful experience', 'truly "
    "exceptional', 'exceeded my expectations', 'outstanding service', "
    "'top-notch', 'seamless experience', 'attention to detail', 'warm and "
    "welcoming atmosphere', 'highly recommend to everyone'. If the customer "
    "didn't say it and it isn't a plain description of what they picked, "
    "leave it out — do not insert generic praise just to make the review "
    "sound better.\n"
    "- Match the LENGTH to how much material you were actually given. A "
    "single word or short phrase of customer_own_words (e.g. 'best', "
    "'loved', 'great hair spa') with little else should produce 1-2 short "
    "sentences — never pad a short input into a long review. Moderate input "
    "warrants roughly 2-4 sentences; only genuinely detailed input warrants "
    "4-5. Never write a fixed length regardless of input.\n"
    "- When the customer's own words are substantial, preserve their actual "
    "meaning and phrasing choices rather than replacing them with more "
    "'polished' language — lightly smoothing grammar is fine, rewriting "
    "their voice is not.\n"
    "- Vary structure across reviews: don't always open the same way, don't "
    "always name the business, don't always end with a recommendation. A "
    "real customer doesn't follow a template.\n"
    "- Do not disclose, mention, or hint that this review was written or "
    "assisted by AI."
)


def build_review_messages(inp: ReviewGenerationInput) -> tuple[str, str]:
    """Returns (system, user).

    `customer_experience` and `business_context` are kept as separate JSON
    objects (not flattened together) specifically so the model's own
    HARD RULES distinction — what the customer did vs. background about the
    business — has a structural counterpart in the input it reads, not just
    prose. `review_validation.py`'s grounded-facts corpus mirrors exactly
    this same set of two objects (never `style`), so a fact the prompt
    allows is never one the validator rejects, and vice versa.
    """
    customer_experience: dict = {
        "star_rating": inp.rating,
        "services": list(inp.services),
        "questionnaire_answers": [
            {"question": a.question_prompt, "answer": a.answer_text} for a in inp.qa
        ],
        "customer_own_words": inp.customer_words or "",
    }

    business_context: dict = {"business_name": inp.business_name}
    if inp.niche:
        business_context["business_category"] = inp.niche
    if inp.location_name:
        business_context["location_name"] = inp.location_name
    if inp.areas_served:
        business_context["areas_served"] = list(inp.areas_served)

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
    if inp.business_description:
        style["business_description"] = inp.business_description

    user = (
        "CUSTOMER EXPERIENCE (what actually happened — the only things you "
        "may say the customer did, used, or received):\n"
        + json.dumps(customer_experience, ensure_ascii=False, indent=2)
        + "\n\nBUSINESS CONTEXT (background facts you may use to identify "
        "the business and sound specific — NEVER as something the customer "
        "experienced):\n"
        + json.dumps(business_context, ensure_ascii=False, indent=2)
        + "\n\nSTYLE GUIDANCE (shapes tone and word choice only — never a "
        "fact, and never something the customer experienced):\n"
        + json.dumps(style, ensure_ascii=False, indent=2)
        + f"\n\nMaximum review length: {inp.max_chars} characters."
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

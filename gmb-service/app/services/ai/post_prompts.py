"""AI-COMMON-4: prompt construction for GMB Business Profile post
generation.

Lives inside the anti-corruption boundary (`app/services/ai/`) but NOT in
`sendlo_ai` — this prompt is Sendlo/GMB's own. Grounding is stated
explicitly in the system prompt (the model may only draw on two supplied
JSON objects — BUSINESS CONTEXT and THIS POST — never invent a third
source of facts), and `post_validation.py` is the mechanical backstop for
the categories that are actually checkable (see that module's docstring).

Uses structured (`json_schema`) output — mirrors review-service's
questionnaire generator, not its plain-text review generator — since a
post genuinely has multiple distinct fields (title/body/CTA), which a
free-text parse would make fragile.
"""

from __future__ import annotations

import json

from app.models.enums import GmbPostType
from app.services.ai.post_input import GMBPostGenerationInput

_POST_SYSTEM = (
    "You write professional Google Business Profile post copy for a local "
    "business. You are given BUSINESS CONTEXT (background approved by the "
    "business), LOCATION (Google-verified facts about where the business "
    "is) and THIS POST (facts specific to the post being requested right "
    "now).\n"
    "\n"
    "WHAT A GOOD POST LOOKS LIKE:\n"
    "- Be useful and complete. Use the available space when it lets you "
    "say something genuinely informative, and stay concise where the "
    "topic needs less. NEVER pad, repeat yourself, or add generic filler "
    "to make the post longer — stop naturally once the content is "
    "complete. The maximum length is a ceiling, not a target.\n"
    "- THIS POST's `topic` (when present) is authoritative: write ABOUT "
    "that topic. Do not replace it, do not switch to a different service, "
    "and do not decide for yourself what else the business offers.\n"
    "- Open with a clear first sentence that says immediately what the "
    "post is about. Where it fits naturally, answer a question a customer "
    "would plausibly ask about the topic (what it is, who it suits, what "
    "to expect) using only supplied facts. Do not force a Q&A or FAQ "
    "format, and never invent facts to answer a question.\n"
    "- Make the post naturally relevant to this business and place: you "
    "may mention the business name, the LOCATION's Google category and "
    "the locality that actually appears in LOCATION's address where it "
    "reads naturally. Mention each only as often as a human writer would; "
    "never repeat the business name, place or service to stuff keywords, "
    "and never promise search rankings.\n"
    "- Geographic details are limited to what LOCATION explicitly "
    "contains. Never invent neighborhoods, landmarks, distances, service "
    "areas, local events or local statistics.\n"
    "- A supplied service name is permission to discuss THAT service only. "
    "It is not permission to invent its benefits, prices, procedures, "
    "durations, guarantees or results.\n"
    "- Keep contact details (phone numbers, emails, URLs) out of the post "
    "body; the call-to-action is handled separately.\n"
    "\n"
    "HARD RULES — never break these:\n"
    "- BUSINESS CONTEXT and THIS POST are the ONLY sources of fact. You may "
    "improve wording, structure, and flow, but you may NEVER invent a "
    "business fact that isn't in one of those two objects.\n"
    "- Never invent or imply: discounts, prices, offers, promotions, dates, "
    "times, availability, contact details, phone numbers, links/URLs, staff "
    "names, service outcomes, guarantees, or certifications that are not "
    "explicitly present in BUSINESS CONTEXT or THIS POST.\n"
    "- An OFFER post must describe ONLY the offer given in THIS POST's "
    "offer_details — never add extra terms, discount amounts, or dates that "
    "are not in that text. An EVENT post must describe ONLY the event given "
    "in THIS POST's event_details, the same way.\n"
    "- Never create urgency that isn't supported by the facts given (no "
    "'limited time', 'today only', 'hurry' unless THIS POST's own text says "
    "so).\n"
    "- Never make a misleading or exaggerated claim.\n"
    "- Never reveal, reference, or hint that this post was written by AI, "
    "or mention any AI provider, model, or software.\n"
    "- Respect forbidden_topics absolutely — never mention them.\n"
    "- Use preferred_phrases where they fit naturally, but never force one "
    "in awkwardly.\n"
    "- Write in the language given. Write plain, professional marketing "
    "prose — no markdown, no hashtags, no emoji unless they appear in the "
    "supplied text already.\n"
    "- Respect the maximum length given below.\n"
    "- Return ONLY JSON matching the provided schema — no prose, no "
    "markdown, no explanation."
)


def post_json_schema() -> dict:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["title", "body", "cta_text"],
        "properties": {
            "title": {"type": ["string", "null"]},
            "body": {"type": "string"},
            "cta_text": {"type": ["string", "null"]},
        },
    }


def build_post_messages(inp: GMBPostGenerationInput) -> tuple[str, str]:
    business_context: dict = {"business_name": inp.business_name}
    if inp.category:
        business_context["business_category"] = inp.category
    if inp.description:
        business_context["description"] = inp.description

    # GMB-10C: Google-owned location facts, kept in their own block so
    # their provenance is never blurred with admin-authored BUSINESS
    # CONTEXT. Phone number is deliberately never included.
    location: dict = {}
    if inp.google_category:
        location["google_category"] = inp.google_category
    if inp.address:
        location["address"] = inp.address
    if inp.website_uri:
        location["website"] = inp.website_uri

    this_post: dict = {"post_type": GmbPostType(inp.post_type).value}
    if inp.topic:
        this_post["topic"] = inp.topic
    if inp.details:
        this_post["details"] = inp.details
    if inp.cta_text:
        this_post["requested_cta"] = inp.cta_text
    if inp.offer_details:
        this_post["offer_details"] = inp.offer_details
    if inp.event_details:
        this_post["event_details"] = inp.event_details

    style: dict = {}
    if inp.brand_tone:
        style["tone"] = inp.brand_tone
    if inp.brand_instructions:
        style["additional_instructions"] = inp.brand_instructions
    if inp.forbidden_topics:
        style["forbidden_topics"] = list(inp.forbidden_topics)
    if inp.preferred_phrases:
        style["preferred_phrases"] = list(inp.preferred_phrases)
    if inp.sign_off:
        style["sign_off"] = inp.sign_off
    if inp.language and inp.language != "en":
        style["language"] = inp.language

    location_block = (
        "\n\nLOCATION (Google-verified facts; the only geographic facts you may use):\n"
        + json.dumps(location, ensure_ascii=False, indent=2)
        if location
        else ""
    )

    user = (
        "BUSINESS CONTEXT (background facts you may use):\n"
        + json.dumps(business_context, ensure_ascii=False, indent=2)
        + location_block
        + "\n\nTHIS POST (the only post-specific facts you may use):\n"
        + json.dumps(this_post, ensure_ascii=False, indent=2)
        + "\n\nSTYLE GUIDANCE (tone and phrasing only — never a fact):\n"
        + json.dumps(style, ensure_ascii=False, indent=2)
        + f"\n\nMaximum body length: {inp.max_chars} characters."
        + "\n\nGenerate the post now, matching the schema."
    )
    return _POST_SYSTEM, user

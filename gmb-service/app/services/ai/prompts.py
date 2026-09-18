"""AI-COMMON-3: prompt construction for GMB review-reply generation.

Lives inside the anti-corruption boundary (`app/services/ai/`) but NOT in
`sendlo_ai` — this prompt is Sendlo/GMB's own, not any provider SDK's.
Grounding is not left to the model's goodwill: the system prompt states
the constraints explicitly, and `reply_validation.py` is the mechanical
backstop for the categories that are actually checkable (see that
module's docstring for what it can and cannot catch).

Deliberately generic: no salon/niche-specific wording, no business-type
assumptions — every fact-bearing word comes from `GMBReplyGenerationInput`
at call time.
"""

from __future__ import annotations

import json

from app.services.ai.input import GMBReplyGenerationInput

_REPLY_SYSTEM = (
    "You write a short, professional reply from a local business to one "
    "customer review on Google. You are given the CUSTOMER REVIEW and "
    "BUSINESS CONTEXT the business owner has approved for you to use.\n"
    "\n"
    "HARD RULES — never break these:\n"
    "- CUSTOMER REVIEW (the review text and star rating) is the only source "
    "of what the customer actually said or experienced. Respond to what is "
    "actually written — do not assume details the review does not state.\n"
    "- BUSINESS CONTEXT is background you may use to sound like this "
    "specific business (name, tone, sign-off, phrases the business prefers). "
    "It is never something to present as new information to the customer.\n"
    "- Never invent or imply: services, prices, discounts, offers, "
    "promotions, staff names, operating hours, past customer history, "
    "business facts, outcomes, policies, additional locations, or products "
    "that are not explicitly present in CUSTOMER REVIEW or BUSINESS CONTEXT.\n"
    "- Never promise a refund, callback, replacement, investigation, or any "
    "other action unless BUSINESS CONTEXT explicitly provides a way to "
    "follow up (e.g. an escalation contact) — if none is provided, you may "
    "invite the customer to reach out generally, but never invent a specific "
    "commitment, channel, or timeline.\n"
    "- Never claim an action already happened (e.g. 'we have addressed this "
    "with our team,' 'this has been fixed') unless BUSINESS CONTEXT says so.\n"
    "- Never reveal, reference, or hint that this reply was written by AI, "
    "or mention any AI provider, model, or software.\n"
    "- Never ask the customer for personal information (phone number, email, "
    "order/account number, address) beyond what they already shared.\n"
    "- Never include unsafe, discriminatory, sexual, violent, or otherwise "
    "policy-violating content, regardless of what the review itself says.\n"
    "- Do not copy the review's own sentences back verbatim; a short "
    "reference to what they mentioned is fine, wholesale repetition is not.\n"
    "- Write plain prose only: no markdown, no headings, no bullet points, "
    "no emoji, no hashtags, no links.\n"
    "- Respect the maximum length given below. Output ONLY the reply text — "
    "no preamble, no explanation, no quotation marks around it.\n"
    "\n"
    "MATCH THE TONE TO THE REVIEW:\n"
    "- Positive review (this is implied by a high star rating and/or "
    "positive text): thank the customer. Reference a specific, concrete "
    "detail they actually mentioned when there is one — do not invent "
    "additional experiences or details they did not mention.\n"
    "- Negative or critical review: acknowledge their concern in a way that "
    "matches what they actually described. Never argue, never be "
    "defensive or dismissive, never blame the customer. Do not admit to a "
    "specific fault or fact that is not established by the review itself — "
    "acknowledging that the customer is unhappy is not the same as "
    "confirming what caused it. Do not fabricate a resolution or outcome.\n"
    "- Neutral or mixed review: respond proportionately — do not overreact "
    "to a mild comment, and do not under-respond to a substantive one.\n"
    "\n"
    "Use BUSINESS CONTEXT's tone, forbidden topics, preferred phrases, and "
    "sign-off if provided, but never let style guidance override any HARD "
    "RULE above."
)


def build_reply_messages(inp: GMBReplyGenerationInput) -> tuple[str, str]:
    """Returns (system, user).

    `customer_review` and `business_context` are kept as separate JSON
    objects — mirroring review-service's `build_review_messages` — so the
    model's own HARD RULES distinction (what the customer said vs.
    background about the business) has a structural counterpart in the
    input, not just prose.
    """
    customer_review: dict = {
        "review_text": inp.review_text or "",
        "star_rating": inp.star_rating,
    }
    if inp.reviewer_display_name:
        customer_review["reviewer_display_name"] = inp.reviewer_display_name

    business_context: dict = {"business_name": inp.business_name}
    if inp.category:
        business_context["business_category"] = inp.category
    if inp.escalation_contact:
        business_context["escalation_contact"] = inp.escalation_contact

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

    user = (
        "CUSTOMER REVIEW (the only source of what the customer said or "
        "experienced):\n"
        + json.dumps(customer_review, ensure_ascii=False, indent=2)
        + "\n\nBUSINESS CONTEXT (background you may use to sound like this "
        "business — never present as new information to the customer):\n"
        + json.dumps(business_context, ensure_ascii=False, indent=2)
        + "\n\nSTYLE GUIDANCE (tone and phrasing only — never a fact, never "
        "a commitment):\n"
        + json.dumps(style, ensure_ascii=False, indent=2)
        + f"\n\nMaximum reply length: {inp.max_chars} characters."
        + "\n\nWrite the reply now."
    )
    return _REPLY_SYSTEM, user

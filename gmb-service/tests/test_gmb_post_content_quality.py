"""GMB-10C: post content quality — token budget, prompt structure, and the
lightweight mechanical validator safeguards (length ceiling, unnatural
repetition, contact details in the body, ungrounded claims).

All structural/deterministic assertions: nothing here scores semantics or
claims a post will rank better. DB-backed input-wiring tests live in
`test_gmb_post_content_quality_service.py`.
"""

from __future__ import annotations

import json

import pytest

from app.core.config import Settings
from app.models.enums import GmbPostType
from app.services.ai.post_input import GMBPostGenerationInput
from app.services.ai.post_prompts import build_post_messages
from app.services.ai.post_router_generator import RouterGMBPostGenerator
from app.services.ai.post_validation import validate_post_output
from app.services.ai.providers.template_post_generator import TemplateGMBPostGenerator
from sendlo_ai import AdapterResult, ProviderError, ProviderPlan, ProviderRouter


def _input(**overrides) -> GMBPostGenerationInput:
    defaults = dict(
        post_type=GmbPostType.UPDATE,
        business_name="Skyra Unisex Salon",
        category=None,
        description="A full-service hair and beauty salon.",
        brand_tone="warm",
        brand_instructions=None,
        forbidden_topics=[],
        preferred_phrases=[],
        sign_off=None,
        language="en",
        topic="Hair Color",
        details=None,
        cta_text=None,
        offer_details=None,
        event_details=None,
        google_category="Hair Salon",
        address="12 Park Street, Kolkata, West Bengal, 700016, IN",
        website_uri="https://skyra.example.com",
        max_chars=1500,
    )
    defaults.update(overrides)
    return GMBPostGenerationInput(**defaults)


def _parsed(body: str, *, title="Hair Color at Skyra", cta="Book a visit") -> dict:
    return {"title": title, "body": body, "cta_text": cta}


# A realistic ~1,400-char body: distinct sentences, no filler loops.
_LONG_BODY = (
    "Hair color is one of the most requested services at Skyra Unisex Salon in Kolkata, and it is "
    "easy to see why. A good color appointment starts with a conversation about the shade you have in "
    "mind, the hair you are starting with, and how much upkeep you are comfortable with. From there, "
    "our stylists talk you through the options so you know what to expect before anything is applied. "
    "If you are new to coloring your hair, a subtle change is a comfortable place to start, while "
    "more confident changes suit clients who already know the look they want. Bring a few reference "
    "photos if you have them; pictures help us understand your idea far better than words alone. "
    "Already colored your hair? Tell us about it, including anything you have used at home, so the "
    "plan fits your hair as it is today. Color care matters just as much as the appointment itself, "
    "so we are happy to explain how to keep your shade looking fresh between visits and which "
    "habits are worth changing. Whether you are refreshing a shade you love or trying something "
    "completely new, you will find a relaxed space, clear communication and a team that listens. "
    "Curious about whether a particular idea would suit you? Ask any question at the salon and we "
    "will answer it honestly, using what we can see in your hair. Skyra Unisex Salon is a full-service "
    "hair and beauty salon, and hair color is just one of the ways we help our clients feel like "
    "themselves. Come in, talk it through, and leave with a plan you are comfortable with."
)


# GMB-11A.1: an accepted AI body must be a developed post (see
# test_gmb_post_substance.py), so single-sentence fixtures whose subject is
# something else (numbers, CTA, grounding) get this neutral, grounded
# development appended; the sentence under test is unchanged.
_DEVELOPMENT = (
    " A good appointment starts with a relaxed conversation about the look you have in mind."
    " Our stylists explain each step before anything begins, so you always know what to expect."
    " Bring reference photos if you have them, because pictures make your idea easier to understand."
)

# A compact but developed post: well under the 1500 ceiling and the
# 150-300 word target, still a complete, useful post.
_COMPACT_BODY = (
    "Planning a new hair color? Start by thinking about how much upkeep suits your routine and how "
    "bold a change you really want. A subtle shift is easier to maintain, while a dramatic change "
    "usually needs more planning. At Skyra Unisex Salon you can talk through your ideas before "
    "anything is applied. Book a visit to plan your next look."
)


# ----------------------------------------------------------------------
# LENGTH
# ----------------------------------------------------------------------
def test_default_token_budget_and_char_ceiling():
    s = Settings()
    assert s.gmb_post_ai_max_output_tokens == 700  # raised from 400
    assert s.gmb_post_ai_output_max_chars == 1500  # ceiling unchanged


def test_token_budget_is_bounded_but_covers_a_full_ceiling_response():
    s = Settings()
    # pessimistic ~3 chars/token for 1500 chars body + title/CTA/JSON overhead
    worst_case_tokens = 1500 // 3 + 20 + 15 + 40
    assert s.gmb_post_ai_max_output_tokens >= worst_case_tokens
    assert s.gmb_post_ai_max_output_tokens <= 1500  # not open-ended


class _CapturingAdapter:
    name = "OPENAI"

    def __init__(self, parsed):
        self._parsed = parsed
        self.max_output_tokens_seen: int | None = None

    async def complete(self, *, model, system, user, max_output_tokens, timeout_seconds, json_schema=None):
        self.max_output_tokens_seen = max_output_tokens
        return AdapterResult(
            text=json.dumps(self._parsed), parsed=self._parsed, model=model,
            prompt_tokens=10, completion_tokens=20, finish_reason="stop", request_id="r",
        )


def _router(adapter):
    return ProviderRouter(
        plans=[ProviderPlan(adapter=adapter, model="m")], per_provider_seconds=15.0, chain_seconds=45.0
    )


@pytest.mark.asyncio
async def test_larger_token_budget_is_passed_to_the_provider():
    adapter = _CapturingAdapter(_parsed(_LONG_BODY))
    budget = Settings().gmb_post_ai_max_output_tokens
    gen = RouterGMBPostGenerator(router=_router(adapter), max_output_tokens=budget)

    await gen.generate(_input())

    assert adapter.max_output_tokens_seen == 700


def test_realistic_long_output_is_accepted_and_within_the_ceiling():
    assert 1200 <= len(_LONG_BODY) <= 1500
    ok, reason = validate_post_output(_parsed(_LONG_BODY), _input())
    assert (ok, reason) == (True, None)


@pytest.mark.asyncio
async def test_long_output_round_trips_through_the_router_with_title_body_cta():
    adapter = _CapturingAdapter(_parsed(_LONG_BODY))
    gen = RouterGMBPostGenerator(router=_router(adapter), max_output_tokens=700)

    out = await gen.generate(_input())

    assert out.body == _LONG_BODY  # not truncated or altered
    assert out.title == "Hair Color at Skyra"
    assert out.cta_text == "Book a visit"
    assert len(out.body) <= 1500


def test_body_at_exactly_the_ceiling_is_accepted():
    sentences = [f"Sentence number {i} explains one more distinct detail of the service." for i in range(40)]
    body = " ".join(sentences)
    body = (body + " " + "z" * 1500)[:1500].rstrip()
    body = body + "." * (1500 - len(body))
    assert len(body) == 1500
    ok, reason = validate_post_output(_parsed(body), _input(topic=None))
    assert reason != "too_long"


def test_output_over_the_ceiling_is_rejected_not_truncated():
    ok, reason = validate_post_output(_parsed("a" * 1501), _input())
    assert (ok, reason) == (False, "too_long")


@pytest.mark.asyncio
async def test_over_ceiling_output_fails_the_router_instead_of_being_sliced():
    adapter = _CapturingAdapter(_parsed("Useful sentence number one. " * 70))
    gen = RouterGMBPostGenerator(router=_router(adapter), max_output_tokens=700)
    with pytest.raises(ProviderError):
        await gen.generate(_input())


def test_compact_but_useful_post_is_accepted():
    assert len(_COMPACT_BODY.split()) < 100
    assert validate_post_output(_parsed(_COMPACT_BODY), _input()) == (True, None)


def test_no_padding_toward_the_ceiling_is_required():
    # nothing demands padding toward 1500 — GMB-11A.1 requires a developed
    # post (see test_gmb_post_substance.py), never a large character count
    assert len(_COMPACT_BODY) < 500
    assert validate_post_output(_parsed(_COMPACT_BODY), _input()) == (True, None)


def test_slogan_that_only_restates_business_and_topic_is_rejected():
    # GMB-11A: pre-11A this tagline passed the 10-char floor alone
    body = "Hair color, done thoughtfully, at Skyra Unisex Salon."
    assert validate_post_output(_parsed(body), _input()) == (False, "insufficient_substance")


# ----------------------------------------------------------------------
# PROMPT STRUCTURE (topic grounding, local SEO / AEO / GEO inputs)
# ----------------------------------------------------------------------
def _json_after(text: str, marker: str) -> dict:
    start = text.index("{", text.index(marker))
    obj, _ = json.JSONDecoder().raw_decode(text, start)
    return obj


def test_system_prompt_no_longer_asks_for_short_copy():
    system, _ = build_post_messages(_input())
    assert "short" not in system.lower()


def test_system_prompt_says_never_pad_and_max_is_a_ceiling():
    system, _ = build_post_messages(_input())
    lowered = system.lower()
    assert "never pad" in lowered
    assert "ceiling, not a target" in lowered
    assert "stop naturally" in lowered


def test_system_prompt_keeps_every_prior_safety_rule():
    system, _ = build_post_messages(_input())
    lowered = system.lower()
    for term in ("discounts", "prices", "contact details", "guarantees", "certifications",
                 "never reveal", "urgency", "misleading", "return only json", "forbidden_topics"):
        assert term in lowered


def test_selected_topic_is_declared_authoritative_and_sent_to_the_model():
    system, user = build_post_messages(_input(topic="Keratin Treatment"))
    assert "authoritative" in system.lower()
    assert "do not switch to a different service" in system.lower()
    assert _json_after(user, "THIS POST")["topic"] == "Keratin Treatment"


def test_location_facts_are_supplied_in_their_own_block():
    _, user = build_post_messages(_input())
    assert user.index("BUSINESS CONTEXT") < user.index("LOCATION") < user.index("THIS POST")
    location = _json_after(user, "LOCATION (")
    assert location == {
        "google_category": "Hair Salon",
        "address": "12 Park Street, Kolkata, West Bengal, 700016, IN",
        "website": "https://skyra.example.com",
    }


def test_business_name_and_selected_service_are_in_the_prompt():
    _, user = build_post_messages(_input())
    assert _json_after(user, "BUSINESS CONTEXT")["business_name"] == "Skyra Unisex Salon"
    assert _json_after(user, "THIS POST")["topic"] == "Hair Color"


def test_location_block_is_omitted_when_no_location_facts_exist():
    _, user = build_post_messages(_input(google_category=None, address=None, website_uri=None))
    assert "LOCATION (" not in user


def test_no_locality_is_manufactured_when_address_is_absent():
    _, user = build_post_messages(_input(address=None))
    location = _json_after(user, "LOCATION (")
    assert "address" not in location


def test_phone_number_is_never_part_of_the_model_input():
    fields = {f for f in GMBPostGenerationInput.__dataclass_fields__}
    assert not any("phone" in f for f in fields)
    system, user = build_post_messages(_input())
    assert "phone_number" not in user


def test_geo_and_aeo_guidance_present_without_quotas():
    system, _ = build_post_messages(_input())
    lowered = system.lower()
    assert "never invent neighborhoods, landmarks" in lowered
    assert "answer a question" in lowered
    assert "do not force a q&a" in lowered
    assert "never promise search rankings" in lowered
    # no keyword-quota style instruction
    for banned in ("at least", "exactly", "times"):
        assert f"include the keyword {banned}" not in lowered


# ----------------------------------------------------------------------
# ANTI-REPETITION
# ----------------------------------------------------------------------
def test_natural_repeated_service_mentions_pass():
    body = (
        "Hair Color is our most requested service. Our Hair Color consultations begin with your goals. "
        "We explain the Hair Color process step by step, from the first shade discussion to aftercare. "
        "Ask about Hair Color maintenance before you leave, and enjoy a relaxed visit with a team that "
        "listens carefully to what you want from your look, whether that is subtle or bold. We take the "
        "time to check your hair's condition, talk through realistic expectations and plan a schedule that "
        "fits your routine, so every appointment feels unhurried and straightforward for everyone."
    )
    assert len(body) > 500
    assert validate_post_output(_parsed(body), _input(topic="Hair Color")) == (True, None)


def test_unnatural_topic_repetition_fails():
    body = "Hair Color! Hair Color today. Best Hair Color. Hair Color for you. Hair Color near you. Hair Color."
    ok, reason = validate_post_output(_parsed(body), _input(topic="Hair Color"))
    assert (ok, reason) == (False, "excessive_topic_repetition")


def test_excessive_business_name_repetition_fails():
    body = ("Skyra Unisex Salon offers color. Choose Skyra Unisex Salon. Skyra Unisex Salon is here. "
            "Visit Skyra Unisex Salon. Trust Skyra Unisex Salon.")
    ok, reason = validate_post_output(_parsed(body), _input(topic=None))
    assert (ok, reason) == (False, "excessive_business_name_repetition")


def test_excessive_location_repetition_fails():
    addr = "12 Park Street, Kolkata"
    body = " ".join([f"Find us at {addr}." for _ in range(1)] + [f"Visit {addr} today." for _ in range(4)])
    ok, reason = validate_post_output(_parsed(body), _input(topic=None, address=addr))
    assert (ok, reason) == (False, "excessive_location_repetition")


def test_same_sentence_repeated_fails():
    body = "We love helping clients feel confident. We love helping clients feel confident. Come visit us."
    ok, reason = validate_post_output(_parsed(body), _input(topic=None))
    assert (ok, reason) == (False, "repeated_sentences")


def test_ordinary_word_repetition_passes():
    body = (
        "Our team takes the time to listen. We listen first, then we suggest options, and we explain each "
        "option clearly so that you can choose what suits you. The salon is calm, the team is friendly, and "
        "the plan is always yours to approve."
    )
    assert validate_post_output(_parsed(body), _input(topic=None)) == (True, None)


# ----------------------------------------------------------------------
# CONTACT INFORMATION (body only; CTA is a separate contract)
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "body,reason",
    [
        ("Call us today on 555-123-4567 to book your appointment.", "phone_number_in_body"),
        ("Call +91 98765 43210 for details about our services.", "phone_number_in_body"),
        ("Email hello@skyra.example.com to book your appointment.", "email_in_body"),
        ("Book at https://skyra.example.com/book for a visit.", "url_in_body"),
        ("Find more at www.skyra.example.com anytime soon.", "url_in_body"),
    ],
)
def test_contact_details_in_body_are_rejected(body, reason):
    assert validate_post_output(_parsed(body), _input(topic=None)) == (False, reason)


def test_valid_cta_text_is_not_rejected_by_the_body_contact_check():
    body = "Hair color consultations are available at Skyra Unisex Salon." + _DEVELOPMENT
    parsed = _parsed(body, cta="Visit https://skyra.example.com")
    assert validate_post_output(parsed, _input(topic=None)) == (True, None)


@pytest.mark.parametrize(
    "body",
    [
        "We have been colouring hair since 1998 and welcome walk-ins seven days a week.",
        "Rated 5 stars by clients who value a relaxed 24/7 booking experience online.",
        "Appointments usually take 2 to 3 hours for a full color service at the salon.",
    ],
)
def test_ordinary_numbers_do_not_false_positive(body):
    assert validate_post_output(_parsed(body + _DEVELOPMENT), _input(topic=None)) == (True, None)


# ----------------------------------------------------------------------
# GROUNDING SAFETY (smallest practical mechanical checks)
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "body,reason",
    [
        ("Enjoy a discount on every hair color service this month.", "unsupported_offer"),
        ("Get free consultations with every color booking today.", "unsupported_offer"),
        ("Hair color starts from $45 at our salon this season.", "unsupported_price"),
        ("We are open until 9pm every day for your convenience.", "unsupported_hours"),
        ("Our award-winning stylists color hair beautifully every day.", "unsupported_claim"),
        ("We are just minutes from the city landmark on Park Street.", "unsupported_claim"),
        ("Every color service is backed by our full satisfaction guarantee.", "unsupported_claim"),
        ("Nearly 95% of clients return for their next color appointment.", "unsupported_statistic"),
        ("Our treatment is clinically proven to repair damaged hair.", "unsupported_claim"),
    ],
)
def test_invented_claims_are_rejected(body, reason):
    assert validate_post_output(_parsed(body), _input(topic=None)) == (False, reason)


def test_claim_is_allowed_when_grounded_in_supplied_input():
    body = "Enjoy 20% off every color service this month at our salon." + _DEVELOPMENT
    inp = _input(topic=None, offer_details="20% off every color service this month", post_type=GmbPostType.OFFER)
    assert validate_post_output(_parsed(body), inp) == (True, None)


# ----------------------------------------------------------------------
# TEMPLATE PROVIDER
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_template_provider_uses_selected_topic_deterministically_within_ceiling():
    gen = TemplateGMBPostGenerator()
    a = await gen.generate(_input(topic="Keratin Treatment"))
    b = await gen.generate(_input(topic="Keratin Treatment"))
    assert a.body == b.body
    assert "Keratin Treatment" in a.body
    assert len(a.body) <= 1500
    assert a.provider == "template"

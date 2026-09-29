"""GMB-11A / GMB-11A.1: the detailed, universal Local Post content contract.

The prompt TARGETS a detailed post (about 150-300 words, capped by the
1500-character ceiling). The validator enforces a much lower HARD FLOOR —
at least 3 sentences and 15 distinct substantive words once the post's own
labels are removed — plus a narrow check that an explicit "we offer X" claim
is grounded in supplied input. Fake adapters only (no SDK, no network).
"""

from __future__ import annotations

import json

import pytest

from app.models.enums import GmbPostType
from app.services.ai.post_input import GMBPostGenerationInput
from app.services.ai.post_prompts import build_post_messages
from app.services.ai.post_router_generator import RouterGMBPostGenerator
from app.services.ai.post_validation import validate_edited_post_body, validate_post_output
from app.services.ai.providers.template_post_generator import TemplateGMBPostGenerator
from sendlo_ai import AdapterResult, AIErrorKind, ProviderError, ProviderPlan, ProviderRouter

_NAME = "Skyra Unisex Salon"
# The production location's real display name (GMB-11 audit).
_PROD_NAME = "Skyra Unisex Salon - Hair, Nails, Laser & beauty Salon"
_ADDRESS = "12 Park Street, Kolkata, West Bengal, 700016, IN"
_SERVICES_HAIR_COLORING = "Services offered: hair coloring."


def _input(**overrides) -> GMBPostGenerationInput:
    """Sparse context by default: name, primary category, address, topic —
    no services, no description (what production actually has)."""
    defaults = dict(
        post_type=GmbPostType.UPDATE,
        business_name=_NAME,
        category=None,
        description=None,
        brand_tone=None,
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
        google_category="Beauty Parlour",
        address=_ADDRESS,
        website_uri="https://skyra.example.com",
        max_chars=1500,
    )
    defaults.update(overrides)
    return GMBPostGenerationInput(**defaults)


def _parsed(body: str, *, title: str | None = "Hair Color", cta: str | None = None) -> dict:
    return {"title": title, "body": body, "cta_text": cta}


def _check(body: str, **kw) -> tuple[bool, str | None]:
    return validate_post_output(_parsed(body), _input(**kw))


def _words(text: str) -> int:
    return len(text.split())


# ----------------------------------------------------------------------
# Deterministic "model outputs"
# ----------------------------------------------------------------------
_SERVICE = (
    "Frizz that returns the moment you step outside can make everyday styling feel like a chore. "
    "A keratin treatment is designed to smooth the surface of the hair so it looks sleeker and becomes "
    "easier to manage between washes. It tends to suit people whose hair is thick, wavy or prone to "
    "puffiness in humid weather, and it can cut down the time you spend with a dryer each morning.\n\n"
    "A few things are worth knowing before you book. Results depend on the current condition of your "
    "hair, so recently colored or chemically treated hair may need a gentler plan. Most people are "
    "asked to avoid washing or tightly tying their hair for a little while afterwards, and a mild "
    "shampoo helps the finish last longer. Regular trims keep the ends healthy as the smoothing "
    "gradually softens.\n\n"
    "Skyra Unisex Salon offers keratin treatments as part of its hair services in Kolkata, and the "
    "team will look at your hair and talk through realistic expectations first. Book an appointment "
    "to discuss whether keratin is right for your hair."
)
_EDUCATIONAL = (
    "Changing your hair color is exciting, but the most satisfying results usually come from a little "
    "planning. Start with how much upkeep fits your life. A shade close to your natural color grows out "
    "softly and needs fewer touch-ups, while a dramatic change shows regrowth sooner and may mean more "
    "regular visits.\n\n"
    "Skin tone and eye color matter too. Warm shades such as copper or golden brown can flatter some "
    "complexions, while cooler ash tones suit others, so it helps to look at photos of people with "
    "coloring similar to yours. Think about your wardrobe and the makeup you wear every day as well, "
    "since a new shade changes how those look.\n\n"
    "Aftercare makes a real difference. Washing with lukewarm water, using a gentle shampoo and limiting "
    "heat styling help color stay vibrant for longer. Sun and chlorine can fade it, so a hat or a quick "
    "rinse after swimming is worth the effort.\n\n"
    "If you are unsure where to begin, the team at Skyra Unisex Salon can talk through your ideas and "
    "what to expect. Visit the salon to plan a color that suits you."
)
_ANNOUNCEMENT = (
    "Finding time for a salon visit after work just became easier. Skyra Unisex Salon now takes evening "
    "appointments on weekdays, so you no longer have to squeeze a haircut or a treatment into a lunch "
    "break or wait for the weekend.\n\n"
    "Evening slots work well for anything from a quick trim to a longer color or smoothing session, and "
    "they give you a calmer start to the next day. If you have been putting off a visit because of your "
    "working hours, this is a simple way to fit it in.\n\n"
    "Ask the team about an evening appointment the next time you plan your visit."
)
_COMPACT = (
    "Skyra Unisex Salon has moved its bridal makeup trials to the upstairs studio at our Park Street "
    "salon. The new room has brighter natural light, so you can see how your makeup will look in "
    "daylight photos. Ask the team about the room when you plan your next trial appointment."
)
_SPARSE = (
    "Thinking about changing your hair color? The right approach depends on the look you want, how "
    "much maintenance you are comfortable with, and how big a change you are planning. A color refresh "
    "can make a noticeable difference while keeping your overall style familiar, while a bigger change "
    "may need more planning and discussion before getting started.\n\n"
    "Before choosing a color, consider the result you want to maintain, how often you are comfortable "
    "refreshing it, and what works naturally with your personal style. A conversation about your "
    "expectations makes it easier to decide on an approach that feels right.\n\n"
    "At Skyra Unisex Salon in Kolkata, you can discuss your hair-color plans and the look you have in "
    "mind. Visit the salon to talk through your options."
)
_RICH = (
    "Hair coloring can refresh a look without changing a haircut at all. The right result depends on "
    "how much of a change you want, how often you are happy to return for touch-ups, and how your hair "
    "has been treated before.\n\n"
    "A root touch-up keeps an existing shade even as it grows out, while an all-over change needs more "
    "planning and aftercare. Gentle shampoo, lukewarm water and less heat styling all help color stay "
    "bright between visits.\n\n"
    "Skyra Unisex Salon offers hair coloring, and the team can look at your hair and talk through the "
    "options that suit your routine. Book an appointment to plan your next color."
)
_HINDI = (
    "बालों का रंग बदलने से पहले यह सोचना ज़रूरी है कि आप नियमित देखभाल के लिए कितना समय दे सकते हैं। "
    "हल्का बदलाव संभालना आसान होता है, जबकि बड़ा बदलाव अधिक योजना और बातचीत माँगता है। "
    "अपनी पसंद और रोज़मर्रा की दिनचर्या के बारे में सोचें, फिर हमारी टीम से अपने विकल्पों पर बात "
    "करने के लिए अपॉइंटमेंट बुक करें।"
)


# ----------------------------------------------------------------------
# ACCEPT
# ----------------------------------------------------------------------
def test_normal_service_post_150_to_300_words_with_rich_context():
    assert 150 <= _words(_SERVICE) <= 300 and len(_SERVICE) <= 1500
    rich = dict(
        topic="Keratin Treatment",
        description=(
            "A full-service hair and beauty salon offering keratin treatments, hair coloring and bridal makeup."
        ),
    )
    assert _check(_SERVICE, **rich) == (True, None)


def test_educational_post_180_to_280_words():
    assert 180 <= _words(_EDUCATIONAL) <= 280 and len(_EDUCATIONAL) <= 1500
    assert _check(_EDUCATIONAL) == (True, None)


def test_legitimate_100_to_200_word_announcement():
    assert 100 <= _words(_ANNOUNCEMENT) <= 200
    grounded = dict(topic="Evening appointments", details="Evening appointments are now available on weekdays.")
    assert _check(_ANNOUNCEMENT, **grounded) == (True, None)


def test_genuinely_compact_but_useful_post_is_accepted():
    assert _words(_COMPACT) < 100
    grounded = dict(topic="Bridal makeup trials", details="Bridal makeup trials now take place in the upstairs studio.")
    assert _check(_COMPACT, **grounded) == (True, None)


def test_sparse_context_with_useful_general_topic_information_is_accepted():
    # the GMB-11A.1 brief's own depth example, sparse context, no services
    assert _check(_SPARSE) == (True, None)
    assert "Kolkata" in _SPARSE and _SPARSE.count("Kolkata") == 1  # local relevance, no stuffing
    assert "Visit the salon" in _SPARSE  # one natural CTA


def test_non_english_developed_post_is_accepted():
    assert _check(_HINDI, language="hi") == (True, None)


def test_supported_cta_field_alongside_body_cta():
    assert validate_post_output(_parsed(_SPARSE, cta="Book now"), _input(cta_text="Book now")) == (True, None)


def test_valid_body_at_exactly_the_1500_char_ceiling_is_accepted():
    body = (_EDUCATIONAL + " " + _SPARSE)[:1499].rstrip() + "."
    body = body + "." * (1500 - len(body))
    assert len(body) == 1500
    assert _check(body) == (True, None)


# ----------------------------------------------------------------------
# SERVICE FACTUALITY — "Hair Color" is a topic, not evidence of a technique
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "claim",
    [
        "Skyra Unisex Salon offers balayage and highlights.",
        "We also offer highlights for every hair type.",
        "The salon specializes in global color.",
        "We now offer Olaplex bond treatments.",
    ],
)
def test_hair_color_topic_with_no_services_cannot_claim_specific_techniques(claim):
    body = _SPARSE.replace("At Skyra Unisex Salon in Kolkata, you can", claim + " You can")
    assert claim in body
    assert _check(body) == (False, "unsupported_service")


@pytest.mark.parametrize(
    "claim",
    [
        "Skyra Unisex Salon offers balayage and highlights.",
        "We also offer highlights for every hair type.",
    ],
)
def test_the_same_technique_claims_pass_once_they_are_actually_supplied(claim):
    body = _SPARSE.replace("At Skyra Unisex Salon in Kolkata, you can", claim + " You can")
    supplied = dict(description="Hair color services: balayage, highlights and root touch-ups.")
    assert _check(body, **supplied) == (True, None)


def test_supplied_hair_coloring_service_allows_a_business_specific_connection():
    assert "offers hair coloring" in _RICH
    assert _check(_RICH, description=_SERVICES_HAIR_COLORING) == (True, None)
    # ...and the claim is exactly what grounding permits: nothing more
    extra = _RICH.replace("offers hair coloring", "offers hair coloring and balayage")
    assert _check(extra, description=_SERVICES_HAIR_COLORING) == (False, "unsupported_service")


def test_generic_offering_language_is_not_a_service_claim():
    body = _SPARSE.replace(
        "At Skyra Unisex Salon in Kolkata, you can", "We offer a relaxed space and friendly advice, and you can"
    )
    assert _check(body) == (True, None)


def test_prompt_for_hair_color_without_services_supplies_no_technique_as_fact():
    system, user = build_post_messages(_input())
    business = _json_after(user, "BUSINESS CONTEXT")
    assert business == {"business_name": _NAME}
    for technique in ("balayage", "highlights", "global color"):
        assert technique not in user.lower()
    lowered = system.lower()
    assert "is not evidence that the business offers" in lowered
    assert "balayage" in lowered and "only say the business offers" in lowered


def test_prompt_with_supplied_hair_coloring_carries_it_as_business_fact():
    _, user = build_post_messages(_input(description=_SERVICES_HAIR_COLORING))
    assert _json_after(user, "BUSINESS CONTEXT")["description"] == _SERVICES_HAIR_COLORING


# ----------------------------------------------------------------------
# REJECT — underdeveloped
# ----------------------------------------------------------------------
_TEASER = (
    "Thinking about refreshing your hair color? Skyra Unisex Salon can help you explore a fresh look. "
    "Visit us to learn more."
)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(_NAME, id="business-name-only"),
        pytest.param(f"{_NAME}: Hair Color", id="business-name-plus-topic"),
        pytest.param("Beauty Parlour", id="category-only"),
        pytest.param("Visit us!!", id="trivially-short"),
        pytest.param(f"{_NAME} offers hair color.", id="one-line-offer"),
        pytest.param("Thinking about changing your hair color? Visit us today.", id="two-sentence-teaser"),
        pytest.param("Hair color is great. Book today.", id="two-sentence-filler"),
        pytest.param(
            "Looking for a fresh new hair color this season? Skyra Unisex Salon is the place to be, "
            "so book your appointment today!",
            id="two-sentence-shallow-promo",
        ),
        pytest.param(_TEASER, id="three-sentence-thin-teaser-from-brief"),
        pytest.param(
            "We provide the best quality service in town. Customer satisfaction is our top priority. "
            "Visit us today for an amazing experience!",
            id="generic-praise-filler",
        ),
        pytest.param(
            "Hair color matters. Hair color is for everyone. Choose hair color with us.",
            id="topic-repeated-without-information",
        ),
        pytest.param(
            f"{_NAME}. {_NAME}! Visit {_NAME}.", id="repeated-business-name-boilerplate"
        ),
        pytest.param("Visit us today! Book now! Call us!", id="generic-cta-filler"),
    ],
)
def test_underdeveloped_bodies_are_rejected(body):
    assert _check(body) == (False, "insufficient_substance")


def test_observed_production_body_is_rejected():
    inp = _input(business_name=_PROD_NAME, topic="Beauty Parlour")
    assert validate_post_output(_parsed(f"{_PROD_NAME}: Beauty Parlour"), inp) == (False, "insufficient_substance")


def test_hashtags_do_not_count_as_substance():
    body = "Hair color refresh. #HairColor #Kolkata #Salon #Beauty #NewLook. Visit us today."
    assert _check(body) == (False, "insufficient_substance")


def test_sign_off_only_is_rejected():
    assert _check("Hair Color — Team Skyra", sign_off="Team Skyra") == (False, "insufficient_substance")


@pytest.mark.asyncio
async def test_template_stub_output_would_never_pass_the_ai_contract():
    """The `template` provider is a dev/CI stub and bypasses this validator
    by design (unchanged by GMB-11A/11A.1)."""
    inp = _input(business_name=_PROD_NAME, topic="Beauty Parlour")
    stub = await TemplateGMBPostGenerator().generate(inp)
    assert stub.body == f"{_PROD_NAME}: Beauty Parlour"
    assert validate_post_output(_parsed(stub.body), inp) == (False, "insufficient_substance")


def test_rich_title_cannot_rescue_a_label_only_body():
    assert validate_post_output(_parsed(_NAME, title=_SPARSE[:200]), _input()) == (False, "insufficient_substance")
    assert validate_post_output(_parsed(_SPARSE, title=None), _input()) == (True, None)


# ----------------------------------------------------------------------
# PRESERVED REJECTIONS — each fabrication inside an otherwise developed
# post keeps its existing, more specific reason
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "sentence,reason",
    [
        ("Enjoy a 20% discount on color this week.", "unsupported_offer"),
        ("Color at the salon starts from ₹499 for new clients.", "unsupported_price"),
        ("The salon stays open until 9pm for evening visits.", "unsupported_hours"),
        ("Skyra is the #1 salon for color in the city.", "unsupported_claim"),
        ("Nearly 95% of clients return for a second color.", "unsupported_statistic"),
        ("Email hello@skyra.example.com to plan your color.", "email_in_body"),
        ("Plan your color at https://skyra.example.com today.", "url_in_body"),
        ("Call +91 98765 43210 to plan your color.", "phone_number_in_body"),
        ("As an AI language model, I wrote this color guide.", "ai_self_disclosure"),
        ("Color care matters every day.\x00", "control_chars"),
    ],
)
def test_existing_rejections_are_preserved(sentence, reason):
    assert _check(_SPARSE + " " + sentence) == (False, reason)


def test_repeated_sentences_are_still_rejected():
    body = _SPARSE + " Color care matters every single day. Color care matters every single day."
    assert _check(body) == (False, "repeated_sentences")


def test_owner_edits_are_not_subject_to_the_ai_substance_or_service_rules():
    assert validate_edited_post_body("Visit us!!", max_chars=1500) == (True, None)
    assert validate_edited_post_body("We now offer balayage.", max_chars=1500) == (True, None)


# ----------------------------------------------------------------------
# PROMPT CONTRACT
# ----------------------------------------------------------------------
def _json_after(text: str, marker: str) -> dict:
    start = text.index("{", text.index(marker))
    obj, _ = json.JSONDecoder().raw_decode(text, start)
    return obj


def test_prompt_sets_the_depth_target_below_the_character_ceiling():
    system, user = build_post_messages(_input())
    lowered = system.lower()
    assert "not a one- or two-sentence promotional blurb" in lowered
    assert "150-300 words" in lowered and "180-280" in lowered and "100-200" in lowered
    assert "at least 4 substantive sentences" in lowered
    assert "character limit wins" in lowered
    assert "ceiling, not a target" in lowered and "not a quota" in lowered
    assert "never pad" in lowered and "stay concise" not in lowered
    assert "Maximum body length: 1500 characters (about 250 words at most" in user


def test_prompt_requires_one_angle_structure_and_one_cta():
    lowered = build_post_messages(_input())[0].lower()
    assert "one strong customer-focused angle" in lowered
    assert "never print these as labels" in lowered
    assert "one natural customer-facing next step" in lowered
    assert "normally once and at most twice" in lowered
    assert "<business name>: <topic>" in lowered


def test_prompt_covers_sparse_context_and_universal_industries():
    lowered = build_post_messages(_input())[0].lower()
    assert "never assume the industry" in lowered
    assert "when business context is sparse" in lowered
    assert "never invent services, products, expertise, facilities, techniques or customer outcomes" in lowered
    assert "no diagnosis" in lowered and "no guaranteed outcomes or returns" in lowered


def test_prompt_bans_stock_openings_and_hype_and_limits_emoji_hashtags():
    lowered = build_post_messages(_input())[0].lower()
    for phrase in ("are you looking for", "unlock", "whether you're looking for", "world-class", "cutting-edge"):
        assert phrase in lowered
    assert "at most 3 emojis and 5 hashtags" in lowered


def test_prompt_forbids_the_full_fabrication_list():
    lowered = build_post_messages(_input())[0].lower()
    for term in (
        "services", "products", "opening hours", "branches", "years of experience", "customer counts",
        "testimonials", "partnerships", "medical outcomes", "financial returns", "awards", "rankings",
        "statistics", "limited slots",
    ):
        assert term in lowered


def test_prompt_sets_no_keyword_quota():
    lowered = build_post_messages(_input())[0].lower()
    assert "include the keyword" not in lowered


# ----------------------------------------------------------------------
# ROUTER — deterministic fake provider outputs
# ----------------------------------------------------------------------
class _Adapter:
    def __init__(self, name: str, parsed: dict, finish: str | None = "stop") -> None:
        self.name, self._parsed, self._finish = name, parsed, finish
        self.calls = 0

    async def complete(self, *, model, system, user, max_output_tokens, timeout_seconds, json_schema=None):
        self.calls += 1
        return AdapterResult(
            text=json.dumps(self._parsed), parsed=self._parsed, model=model,
            prompt_tokens=10, completion_tokens=20, finish_reason=self._finish, request_id="r",
        )


def _router(*adapters):
    return ProviderRouter(
        plans=[ProviderPlan(adapter=a, model="m") for a in adapters], per_provider_seconds=15.0, chain_seconds=45.0
    )


async def _generate(*adapters, **overrides):
    return await RouterGMBPostGenerator(router=_router(*adapters), max_output_tokens=700).generate(_input(**overrides))


@pytest.mark.asyncio
async def test_length_truncated_output_falls_back_even_when_its_json_is_valid():
    cut = _Adapter("OPENAI", _parsed(_SPARSE), finish="length")
    good = _Adapter("GEMINI", _parsed(_SPARSE))
    out = await _generate(cut, good)
    assert out.provider == "GEMINI" and cut.calls == 1 and good.calls == 1


@pytest.mark.asyncio
async def test_length_truncated_output_everywhere_is_a_malformed_output_failure():
    with pytest.raises(ProviderError) as exc:
        await _generate(_Adapter("OPENAI", _parsed(_SPARSE), "length"), _Adapter("GEMINI", _parsed(_SPARSE), "length"))
    assert exc.value.kind is AIErrorKind.MALFORMED_OUTPUT


@pytest.mark.asyncio
async def test_thin_model_output_is_rejected_and_falls_back_to_a_developed_post():
    out = await _generate(_Adapter("OPENAI", _parsed(_TEASER)), _Adapter("GEMINI", _parsed(_SPARSE)))
    assert out.provider == "GEMINI" and out.body == _SPARSE


@pytest.mark.asyncio
async def test_thin_model_output_everywhere_is_a_validation_error_never_a_success():
    with pytest.raises(ProviderError) as exc:
        await _generate(_Adapter("OPENAI", _parsed(_TEASER)), _Adapter("GEMINI", _parsed(f"{_NAME}: Hair Color")))
    assert exc.value.kind is AIErrorKind.VALIDATION_ERROR


@pytest.mark.asyncio
async def test_model_inventing_balayage_without_services_falls_back():
    invented = _SPARSE.replace(
        "At Skyra Unisex Salon in Kolkata, you can", "Skyra Unisex Salon offers balayage. You can"
    )
    out = await _generate(_Adapter("OPENAI", _parsed(invented)), _Adapter("GEMINI", _parsed(_SPARSE)))
    assert out.provider == "GEMINI"
    assert "balayage" not in out.body.lower()


@pytest.mark.asyncio
async def test_model_connecting_supplied_hair_coloring_service_succeeds():
    out = await _generate(_Adapter("OPENAI", _parsed(_RICH)), description=_SERVICES_HAIR_COLORING)
    assert out.provider == "OPENAI" and "offers hair coloring" in out.body


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ["stop", None, "other"])
async def test_non_length_finish_reasons_are_unaffected(finish):
    out = await _generate(_Adapter("OPENAI", _parsed(_SPARSE), finish=finish))
    assert out.body == _SPARSE

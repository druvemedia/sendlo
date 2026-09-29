"""GMB-11E: validator hardening + rejection observability.

Closes the gaps the Sept-29 production audit proved: service claims phrased as
"we are offering / to offer / services we offer include", invented business
changes ("expanded our range", "new products from trusted brands", "latest
technologies", "trained in ..."), multi-action CTAs, and a cheap exact-opening
repeat check against the GMB-11D history. Grounding is still ONLY the current
business facts — never RECENT POSTS. Fake adapters only (no network).
"""

from __future__ import annotations

import json

import pytest

from app.models.enums import GmbPostType
from app.services.ai.post_input import BusinessService, GMBPostGenerationInput, RecentPost
from app.services.ai.post_router_generator import PostOutputRejectedError, RouterGMBPostGenerator
from app.services.ai.post_validation import validate_edited_post_body, validate_post_output
from sendlo_ai import AdapterResult, AIErrorKind, ProviderError, ProviderPlan, ProviderRouter
from tests.test_gmb_post_substance import _RICH, _SPARSE

_ANCHOR = "At Skyra Unisex Salon in Kolkata, you can"


def _input(**overrides) -> GMBPostGenerationInput:
    defaults = dict(
        post_type=GmbPostType.UPDATE, business_name="Skyra Unisex Salon", category=None, description=None,
        brand_tone=None, brand_instructions=None, topic="Hair Color", google_category="Beauty Parlour",
        address="12 Park Street, Kolkata, West Bengal, 700016, IN", max_chars=1500,
    )
    defaults.update(overrides)
    return GMBPostGenerationInput(**defaults)


def _with(sentence: str) -> str:
    body = _SPARSE.replace(_ANCHOR, f"{sentence} You can")
    assert sentence in body
    return body


def _check(body: str, cta: str | None = None, **kw) -> tuple[bool, str | None]:
    return validate_post_output({"title": None, "body": body, "cta_text": cta}, _input(**kw))


# ======================================================================
# A. SERVICE CLAIMS — natural phrasings no longer bypass the check
# ======================================================================
@pytest.mark.parametrize(
    "claim",
    [
        "We offer balayage for every hair type.",
        "We are offering balayage this season.",
        "We're now offering balayage.",
        "Our salon is offering balayage.",
        "We are happy to offer balayage.",
        "The services we offer include balayage.",
        "Services we offer include balayage and highlights.",
        "We take pride in offering balayage.",
    ],
)
def test_unsupported_service_claim_variants_are_rejected(claim):
    assert _check(_with(claim)) == (False, "unsupported_service")


def test_topic_hair_color_does_not_make_balayage_a_service():
    assert _check(_with("We are offering balayage."), topic="Hair Color") == (False, "unsupported_service")


def test_supplied_service_grounds_the_same_claim_variants():
    services = [BusinessService(name="Balayage")]
    for claim in ("We are offering balayage this season.", "The services we offer include balayage."):
        assert _check(_with(claim), services=services) == (True, None)


def test_supplied_hair_coloring_grounds_hair_coloring_but_not_balayage():
    services = [BusinessService(name="Hair coloring")]
    assert _check(_with("The services we offer include hair coloring."), services=services) == (True, None)
    assert _check(_RICH, services=services) == (True, None)
    assert _check(_with("We are offering hair coloring and balayage."), services=services) == (
        False, "unsupported_service",
    )


def test_a_service_description_remains_grounding():
    services = [BusinessService(name="Hair coloring", description="Root touch-ups and balayage")]
    assert _check(_with("We are offering balayage this season."), services=services) == (True, None)


@pytest.mark.parametrize(
    "sentence",
    [
        "Balayage is a hand-painted technique that grows out softly.",
        "Some people prefer highlights because they blend with natural colour.",
        "We are happy to offer tips on keeping your colour fresh.",
        "We strive to offer a variety of services designed to suit different routines.",
        "We take pride in offering a wide range of services.",
    ],
)
def test_educational_or_generic_mentions_are_not_service_claims(sentence):
    assert _check(_with(sentence)) == (True, None)


# ======================================================================
# B. INVENTED BUSINESS CHANGES
# ======================================================================
@pytest.mark.parametrize(
    "sentence",
    [
        "We have expanded our range of treatments this month.",
        "We recently introduced new products for colour care.",
        "We have introduced new products from our partners.",
        "We only use products from trusted brands.",
        "Our salon uses the latest beauty technologies.",
        "We are investing in modern equipment for every chair.",
        "Our stylists are trained in advanced colour correction.",
        "Our team is fully trained.",
        "We recently upgraded our salon interiors.",
    ],
)
def test_unsupported_business_change_claims_are_rejected(sentence):
    assert _check(_with(sentence)) == (False, "unsupported_business_change")


@pytest.mark.parametrize(
    "sentence,description",
    [
        ("We have expanded our range of treatments this month.",
         "We recently expanded our range of treatments to include nail art."),
        ("We only use products from trusted brands.", "All colour products come from trusted brands."),
        ("Our stylists are trained in advanced colour correction.",
         "Our stylists are trained in advanced colour correction."),
        ("Our salon uses the latest beauty technologies.", "The salon uses the latest beauty technologies."),
    ],
)
def test_grounded_business_changes_are_allowed(sentence, description):
    assert _check(_with(sentence), description=description) == (True, None)


@pytest.mark.parametrize(
    "sentence",
    [
        "Explore the latest trends in hair colour this season.",
        "Enjoy a modern, relaxed look that suits your routine.",
        "Our friendly team will help you choose a shade.",
        "A trained eye can spot which tones suit your skin.",
    ],
)
def test_ordinary_marketing_language_is_not_over_rejected(sentence):
    assert _check(_with(sentence)) == (True, None)


# ======================================================================
# C. CTA — one action
# ======================================================================
@pytest.mark.parametrize(
    "cta",
    [
        "Book your appointment today",
        "Visit us to explore the service",
        "Speak with our team about your requirements",
        "Come in and see the new look",
        "Stop by and visit us",
        "Call now to book your slot",
        "Discover your next colour",
        "Please book online today!",
        None,
        "",
    ],
)
def test_single_action_ctas_are_accepted(cta):
    assert _check(_SPARSE, cta) == (True, None)


@pytest.mark.parametrize(
    "cta",
    [
        "Call us and book now",
        "Visit us or call today",
        "Message us and follow us",
        "Book now and share this post",
        "Call us, visit us, and book",
        "Visit us or book your appointment today!",  # seen in production
    ],
)
def test_multi_action_ctas_are_rejected(cta):
    assert _check(_SPARSE, cta) == (False, "invalid_cta")


def test_owner_edits_are_not_subject_to_the_new_ai_rules():
    assert validate_edited_post_body("We are offering balayage and have expanded our range.", max_chars=1500) == (
        True, None,
    )


# ======================================================================
# F. EXACT OPENING REPEAT vs RECENT POSTS (GMB-11D history, already loaded)
# ======================================================================
def _recent(body: str, title: str | None = None) -> RecentPost:
    return RecentPost(post_type="UPDATE", title=title, body=body, cta_text=None,
                      topic_kind="MANUAL", topic_label="Hair Color")


def test_reusing_a_recent_opening_sentence_verbatim_is_rejected():
    opening = _SPARSE.split("?")[0] + "?"
    history = [_recent(f"{opening.upper()}  Completely different rest of the post.")]
    assert _check(_SPARSE, recent_posts=history) == (False, "repeated_recent_opening")


def test_a_different_opening_or_same_title_is_not_a_repeat():
    history = [_recent("Choosing a colour starts with your routine. Other text.", title="Hair color")]
    assert _check(_SPARSE, recent_posts=history) == (True, None)


def test_very_short_openings_are_not_compared():
    body = "Hello! " + _SPARSE
    assert _check(body, recent_posts=[_recent("Hello! Something else entirely here.")]) == (True, None)


# ======================================================================
# HISTORY NEVER GROUNDS
# ======================================================================
def test_history_does_not_ground_services_offers_or_business_changes():
    history = [_recent("Skyra Unisex Salon offers balayage. We have expanded our range of treatments. "
                       "Enjoy a 20% discount!")]
    assert _check(_with("We are offering balayage."), recent_posts=history) == (False, "unsupported_service")
    assert _check(_with("We have expanded our range of treatments."), recent_posts=history) == (
        False, "unsupported_business_change",
    )
    assert _check(_SPARSE + " Enjoy a 20% discount on colour.", recent_posts=history) == (False, "unsupported_offer")


def test_current_service_stays_supported_with_history_present():
    history = [_recent("An older post about nail art.")]
    assert _check(_RICH, services=[BusinessService(name="Hair coloring")], recent_posts=history) == (True, None)


# ======================================================================
# D/E. ROUTER: reason + finish_reason ride on the final rejection error
# ======================================================================
class _Adapter:
    def __init__(self, name: str, parsed: dict, finish: str | None) -> None:
        self.name, self._parsed, self._finish = name, parsed, finish
        self.calls = 0

    async def complete(self, *, model, system, user, max_output_tokens, timeout_seconds, json_schema=None):
        self.calls += 1
        return AdapterResult(text=json.dumps(self._parsed), parsed=self._parsed, model=model, prompt_tokens=1,
                             completion_tokens=1, finish_reason=self._finish, request_id="r")


class _Failing:
    name = "GEMINI"
    calls = 0

    async def complete(self, **_kw):
        self.calls += 1
        raise ProviderError(AIErrorKind.RATE_LIMITED, provider="GEMINI")


def _gen(*adapters) -> RouterGMBPostGenerator:
    router = ProviderRouter(plans=[ProviderPlan(adapter=a, model="m") for a in adapters],
                            per_provider_seconds=15.0, chain_seconds=45.0)
    return RouterGMBPostGenerator(router=router, max_output_tokens=700)


def _parsed(body: str, cta: str | None = None) -> dict:
    return {"title": None, "body": body, "cta_text": cta}


@pytest.mark.asyncio
async def test_final_rejection_carries_the_last_rejected_outputs_reason_and_finish_reason():
    a = _Adapter("OPENAI", _parsed(_SPARSE, "Visit us or call today"), finish="stop")
    b = _Adapter("GEMINI", _parsed("Hair color is great. Book today."), finish="content_filter")
    with pytest.raises(PostOutputRejectedError) as exc:
        await _gen(a, b).generate(_input())
    err = exc.value
    assert isinstance(err, ProviderError) and err.kind is AIErrorKind.VALIDATION_ERROR
    assert (err.rejection_reason, err.finish_reason, err.provider) == ("insufficient_substance", "content_filter",
                                                                       "GEMINI")
    assert (a.calls, b.calls) == (1, 1)  # still exactly one call per provider


@pytest.mark.asyncio
async def test_truncation_is_reported_as_truncated_output_with_length():
    with pytest.raises(PostOutputRejectedError) as exc:
        await _gen(_Adapter("OPENAI", _parsed(_SPARSE), finish="length")).generate(_input())
    assert exc.value.kind is AIErrorKind.MALFORMED_OUTPUT
    assert (exc.value.rejection_reason, exc.value.finish_reason) == ("truncated_output", "length")


@pytest.mark.asyncio
async def test_a_non_rejection_final_error_is_passed_through_unchanged():
    a = _Adapter("OPENAI", _parsed("Hair color is great. Book today."), finish="stop")
    with pytest.raises(ProviderError) as exc:
        await _gen(a, _Failing()).generate(_input())
    assert exc.value.kind is AIErrorKind.RATE_LIMITED
    assert not isinstance(exc.value, PostOutputRejectedError)

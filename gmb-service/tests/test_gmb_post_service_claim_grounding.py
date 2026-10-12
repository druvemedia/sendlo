"""GMB-13A: `unsupported_service` false positives (Phase A findings F-1, F-2, F-7).

The 2026-10-12 production series failures were `unsupported_service` rejections
of otherwise valid posts. The check stays a narrow grounding rule — every content
word of a BUSINESS service claim must already be supplied — but it no longer
rejects:
  * British/American spelling of a supplied service ("colouring" vs "Hair Coloring");
  * general information whose subject is not the business ("Sunlight provides ...");
  * ordinary descriptive adjectives inside a grounded claim ("gentle hair colour").
Invented services stay rejected in every phrasing. Pure: no DB, no network.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest

from app.core.config import get_settings
from app.services.ai.post_input import BusinessService
from app.services.ai.post_router_generator import PostOutputRejectedError, RouterGMBPostGenerator
from app.services.ai.post_validation import unsupported_service_diagnostics, validate_post_output
from app.services.post_topic_selection import SelectedTopic
from sendlo_ai import AdapterResult, AIErrorKind, ProviderError, ProviderPlan, ProviderRouter
from tests.test_gmb_post_substance import _SPARSE
from tests.test_gmb_post_validation_hardening import _check, _input, _with

_HAIR_COLORING = [BusinessService(name="Hair Coloring")]
_REJECT = (False, "unsupported_service")
_PASS = (True, None)


# ======================================================================
# F-1a: spelling variants are compared, never rewritten
# ======================================================================
@pytest.mark.parametrize(
    "sentence",
    [
        "We offer hair coloring for every season.",
        "We offer hair colouring for every season.",
        "We offer hair colour for every season.",
        "We  offer   HAIR   COLOURING for every season.",
        "Skyra Unisex Salon offers hair colouring.",
        "Our salon specialises in hair colour.",
    ],
)
def test_spelling_and_case_variants_of_a_supplied_service_pass(sentence):
    assert _check(_with(sentence), services=_HAIR_COLORING) == _PASS


def test_a_british_spelled_supplied_service_grounds_the_american_spelling():
    assert _check(_with("We offer hair color for every season."),
                  services=[BusinessService(name="Hair Colouring")]) == _PASS


@pytest.mark.parametrize(
    "sentence",
    [
        "We offer colour correction.",       # a different service, not a spelling of a supplied one
        "We offer hair colourist training.",
        "We offer colonic hydrotherapy.",   # looks like "coloring", shares no word with it
        "We offer collagen facials.",
    ],
)
def test_similar_looking_but_different_services_are_still_rejected(sentence):
    assert _check(_with(sentence), services=_HAIR_COLORING) == _REJECT


def test_the_post_text_is_never_rewritten():
    body = _with("We offer hair colouring for every season.")
    parsed = {"title": None, "body": body, "cta_text": None}
    before = dict(parsed)
    assert validate_post_output(parsed, _input(services=_HAIR_COLORING)) == _PASS
    assert parsed == before


# ======================================================================
# F-1b: only claims about THE BUSINESS are service claims
# ======================================================================
@pytest.mark.parametrize(
    "sentence",
    [
        "Sunlight provides vitamin D but fades color over time.",
        "A good conditioner provides lasting moisture.",
        "Monsoon humidity offers new challenges for coloured hair.",
        "Regular trimming provides healthier ends.",
        "Choose a stylist who offers a patch test before any new dye.",
    ],
)
def test_general_information_is_not_a_business_service_claim(sentence):
    assert _check(_with(sentence)) == _PASS


def test_a_word_of_the_business_name_keeps_the_sentence_a_business_claim():
    # Conservative on purpose: "salon" is part of "Skyra Unisex Salon", so even
    # "a salon" is treated as possibly this business and judged.
    assert _check(_with("Choose a salon that offers a patch test before any new dye.")) == _REJECT


@pytest.mark.parametrize(
    "sentence",
    [
        "We offer balayage.",
        "Skyra Unisex Salon offers balayage.",
        "Our team specialises in microblading.",
        "Our salon provides nail extensions.",
        "The salon provides nail extensions.",
        "The stylists are offering keratin smoothing.",
        "At Skyra, balayage specialists are offering balayage.",
        "Offers balayage and nail art.",                 # no subject: the business is implied
        "This season it provides balayage for everyone.",  # anaphoric: ambiguous -> checked
        "Here, balayage is now offering a new look.",      # anaphoric "here" -> checked
        "Unisex balayage provides a natural finish.",      # a business-name word -> checked
    ],
)
def test_business_service_claims_are_still_checked_in_every_supported_phrasing(sentence):
    assert _check(_with(sentence)) == _REJECT


# ----------------------------------------------------------------------
# GMB-13B (R-1): unrecognised subjects FAIL CLOSED — the five confirmed bypasses
# ----------------------------------------------------------------------
def test_unlisted_business_noun_with_the_is_checked_for_another_industry():
    assert _check(_with("The gym offers personal training sessions."), business_name="FitZone",
                  google_category="Gym", topic="Fitness") == _REJECT
    assert _check(_with("The gym offers personal training sessions."), business_name="FitZone",
                  google_category="Gym", topic="Fitness", services=[BusinessService(name="Yoga")]) == _REJECT


@pytest.mark.parametrize(
    "sentence",
    [
        "The academy offers balayage courses.",
        "Skyra's menu offers balayage.",
        "Skyra’s menu offers balayage.",
        "Your visit provides balayage and nail art.",
        "Every visit offers balayage.",
    ],
)
def test_confirmed_bypasses_are_rejected(sentence):
    assert _check(_with(sentence)) == _REJECT
    assert _check(_with(sentence), services=[]) == _REJECT


@pytest.mark.parametrize(
    "sentence",
    [
        "Kolkata's newest gym offers balayage.",       # any possessive is a specific determiner
        "Unisex Salon's menu offers balayage.",        # multi-word name, possessive last word
        "That studio offers balayage.",
        "Each package provides balayage.",
        "Any booking provides balayage.",
        "A new service offers balayage.",              # "a", but the subject names an offering
        "A visit to Skyra offers balayage.",           # "a", but the business is named
        "A stylist at our salon offers balayage.",     # "a", but first person
        "Many of our stylists are offering balayage.",  # "many", but first person
        "Some sessions provide balayage, and the studio offers balayage.",
    ],
)
def test_general_looking_openings_cannot_disguise_a_business_claim(sentence):
    assert _check(_with(sentence)) == _REJECT


@pytest.mark.parametrize(
    "sentence",
    [
        "Sunlight provides vitamin D.",
        "A good conditioner provides lasting moisture.",
        "Some research provides useful guidance on colour care.",
        "Many salons are offering balayage this season.",
        "Most sunscreen provides some protection for coloured hair.",
        "With a little care at home, balayage offers a softer grow-out.",
    ],
)
def test_genuinely_general_statements_stay_exempt(sentence):
    assert _check(_with(sentence)) == _PASS


@pytest.mark.parametrize(
    "sentence,services,expected",
    [
        ("We offer hair coloring.", _HAIR_COLORING, _PASS),
        ("We offer balayage.", _HAIR_COLORING, _REJECT),
        ("Our stylists are offering hair colour.", _HAIR_COLORING, _PASS),
        ("The team provides balayage.", _HAIR_COLORING, _REJECT),
        ("Skyra Unisex Salon offers hair colouring.", _HAIR_COLORING, _PASS),
        ("Skyra Unisex Salon offers balayage.", [], _REJECT),
        ("Skyra's menu offers hair colouring.", _HAIR_COLORING, _PASS),
    ],
)
def test_business_claims_still_ground_against_supplied_services(sentence, services, expected):
    assert _check(_with(sentence), services=services) == expected


def test_a_general_sentence_does_not_hide_a_later_business_claim():
    body = _with("Sunlight provides vitamin D. We offer balayage.")
    assert _check(body) == _REJECT


# ======================================================================
# F-1c: a closed list of descriptive adjectives; nouns stay strict
# ======================================================================
@pytest.mark.parametrize(
    "sentence",
    [
        "We offer gentle hair colour.",
        "We offer gentle, long-lasting hair colour.",
        "Our stylists are offering quick, natural-looking hair coloring.",
        "We offer Fresh, Simple hair colouring.",
        "We offer thorough  hair-colour consultations.",
    ],
)
def test_descriptive_adjectives_inside_a_grounded_claim_pass(sentence):
    assert _check(_with(sentence), services=_HAIR_COLORING) == _PASS


@pytest.mark.parametrize(
    "sentence",
    [
        "We offer gentle balayage.",
        "We offer quick, natural balayage.",
        "We offer long-lasting keratin smoothing.",
        "We offer organic hair colour.",   # "organic" is a claim, not a listed adjective
        "We offer painless hair colour.",
    ],
)
def test_adjectives_never_ground_an_unsupplied_service_or_claim(sentence):
    assert _check(_with(sentence), services=_HAIR_COLORING) == _REJECT


# ======================================================================
# Empty catalogue
# ======================================================================
def test_empty_catalogue_still_rejects_a_business_claim_for_an_unknown_service():
    assert _check(_with("We offer microblading."), services=[]) == _REJECT


# ======================================================================
# F-7: the owner's REQUESTED CTA grounds; the GENERATED CTA never does
# ======================================================================
def test_the_owners_requested_cta_is_owner_supplied_grounding():
    sentence = "We offer bridal packages for the wedding season."
    assert _check(_with(sentence)) == _REJECT
    assert _check(_with(sentence), cta_text="Ask about our bridal packages") == _PASS


def test_a_generated_cta_never_grounds_a_service_claim():
    body = _with("We offer balayage.")
    assert _check(body, cta="Book your balayage") == _REJECT


def test_an_unrelated_service_is_not_grounded_by_a_cta_about_something_else():
    body = _with("We offer balayage.")
    assert _check(body, cta_text="Book your haircut") == _REJECT


def test_the_cta_single_action_contract_is_unchanged():
    body = _with("We offer hair colouring.")
    assert _check(body, cta="Book your colour appointment", services=_HAIR_COLORING) == _PASS
    assert _check(body, cta="Visit us or book your appointment today!", services=_HAIR_COLORING) == (
        False, "invalid_cta",
    )


# ======================================================================
# F-2: sanitised, bounded diagnostics — never the body
# ======================================================================
def _parsed(body: str, cta: str | None = None) -> dict:
    return {"title": None, "body": body, "cta_text": cta}


def test_diagnostics_name_only_the_ungrounded_words():
    tokens = unsupported_service_diagnostics(_parsed(_with("We offer gentle balayage and microblading.")), _input())
    assert tokens == ("balayage", "microblading")


def test_diagnostics_are_bounded_and_sanitised():
    long_word = "x" * 80
    body = _with(f"We offer alpha, beta, gamma, delta, {long_word}.")
    tokens = unsupported_service_diagnostics(_parsed(body), _input())
    assert len(tokens) == 3
    assert all(len(t) <= 32 for t in tokens)
    tokens = unsupported_service_diagnostics(_parsed(_with(f"We offer {long_word}.")), _input())
    assert tokens == ("x" * 32,)


def test_diagnostics_are_empty_for_a_grounded_or_malformed_output():
    assert unsupported_service_diagnostics(_parsed(_with("We offer hair colouring.")),
                                           _input(services=_HAIR_COLORING)) == ()
    assert unsupported_service_diagnostics(None, _input()) == ()
    assert unsupported_service_diagnostics({"body": 3}, _input()) == ()


class _Adapter:
    def __init__(self, name: str, parsed: dict) -> None:
        self.name, self._parsed = name, parsed
        self.calls = 0

    async def complete(self, *, model, system, user, max_output_tokens, timeout_seconds, json_schema=None):
        self.calls += 1
        return AdapterResult(text=json.dumps(self._parsed), parsed=self._parsed, model=model, prompt_tokens=1,
                             completion_tokens=1, finish_reason="stop", request_id="r")


def _gen(*adapters) -> RouterGMBPostGenerator:
    router = ProviderRouter(plans=[ProviderPlan(adapter=a, model="m") for a in adapters],
                            per_provider_seconds=15.0, chain_seconds=45.0)
    return RouterGMBPostGenerator(router=router, max_output_tokens=700)


@pytest.mark.asyncio
async def test_rejection_error_carries_tokens_reason_and_unchanged_kind():
    a = _Adapter("OPENAI", _parsed(_with("We offer balayage.")))
    with pytest.raises(PostOutputRejectedError) as exc:
        await _gen(a).generate(_input())
    err = exc.value
    assert isinstance(err, ProviderError) and err.kind is AIErrorKind.VALIDATION_ERROR
    assert err.rejection_reason == "unsupported_service"
    assert err.rejection_tokens == ("balayage",)
    assert a.calls == 1


@pytest.mark.asyncio
async def test_other_rejections_carry_no_tokens():
    a = _Adapter("OPENAI", _parsed("Hair color is great. Book today."))
    with pytest.raises(PostOutputRejectedError) as exc:
        await _gen(a).generate(_input())
    assert exc.value.rejection_reason == "insufficient_substance"
    assert exc.value.rejection_tokens == ()


class _Attempts:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    async def create(self, **kw):
        self.rows.append(kw)


class _Db:
    async def commit(self) -> None:
        pass


@pytest.mark.asyncio
async def test_failure_log_has_only_sanitised_tokens_and_no_column_or_body(monkeypatch):
    from app.services import gmb_post_generation_service as module

    logged: list[tuple[str, dict]] = []
    monkeypatch.setattr(module.logger, "warning", lambda event, extra=None, **_: logged.append((event, extra)))
    attempts = _Attempts()
    service = module.GmbPostGenerationService(
        db=_Db(), settings=get_settings(), location_repo=None, context_repo=None, attempt_repo=attempts,
        generator=None, owner_service_repo=object(),
    )
    body = _with("We offer balayage.")
    source = ProviderError(AIErrorKind.VALIDATION_ERROR, provider="OPENAI", model="m")
    exc = PostOutputRejectedError(source, rejection_reason="unsupported_service", finish_reason="stop",
                                  rejection_tokens=("balayage",))
    location = SimpleNamespace(id=uuid.uuid4())
    topic = SelectedTopic(text="Hair Color", kind="MANUAL", key=None, label="Hair Color")
    with pytest.raises(Exception):  # noqa: B017 - the existing ExternalServiceException path
        await service._fail(location, _input(), topic, error_kind="VALIDATION_ERROR", provider="OPENAI", model="m",
                            cause=exc, rejection_reason="unsupported_service", finish_reason="stop",
                            rejection_tokens=exc.rejection_tokens)

    (event, extra), = logged
    assert event == "gmb_post_generation.failed"
    assert extra["rejection_reason"] == "unsupported_service"
    assert extra["rejection_tokens"] == ["balayage"]
    assert body not in json.dumps(extra) and "We offer" not in json.dumps(extra)
    # nothing new is persisted: the attempt row keeps its existing columns only
    assert "rejection_tokens" not in attempts.rows[0]
    assert attempts.rows[0]["rejection_reason"] == "unsupported_service"


@pytest.mark.asyncio
async def test_failure_log_shape_is_unchanged_without_tokens(monkeypatch):
    from app.services import gmb_post_generation_service as module

    logged: list[dict] = []
    monkeypatch.setattr(module.logger, "warning", lambda event, extra=None, **_: logged.append(extra))
    service = module.GmbPostGenerationService(
        db=_Db(), settings=get_settings(), location_repo=None, context_repo=None, attempt_repo=_Attempts(),
        generator=None, owner_service_repo=object(),
    )
    topic = SelectedTopic(text=None, kind="NONE", key=None, label=None)
    with pytest.raises(Exception):  # noqa: B017
        await service._fail(SimpleNamespace(id=uuid.uuid4()), _input(), topic, error_kind="TIMEOUT",
                            provider=None, model=None, cause=TimeoutError())
    assert set(logged[0]) == {"location_id", "error_kind", "rejection_reason", "finish_reason"}


def test_sparse_fixture_itself_still_passes():
    assert _check(_SPARSE) == _PASS


# ======================================================================
# GMB-13C: linking words between offerings behave like "and", not a boundary
# (production 2026-10-12: a grounded claim rejected on the token "paired")
# ======================================================================
_SPA_AND_MASSAGE = [BusinessService(name="Hair Spa"), BusinessService(name="Head Massage")]
_LINKS = [
    "paired with", "combined with", "coupled with", "followed by", "complemented by",
    "alongside", "plus", "together with", "along with",
]


@pytest.mark.parametrize("link", _LINKS)
def test_a_linking_word_between_two_grounded_services_passes(link):
    assert _check(_with(f"We offer hair spa {link} head massage."), services=_SPA_AND_MASSAGE) == _PASS


@pytest.mark.parametrize("link", _LINKS)
@pytest.mark.parametrize("invented", ["balayage", "microblading"])
def test_a_linking_word_never_hides_an_unsupported_second_service(link, invented):
    assert _check(_with(f"We offer hair spa {link} {invented}."), services=_SPA_AND_MASSAGE) == _REJECT


@pytest.mark.parametrize("sentence", [
    "We offer a hair spa paired with a relaxing head massage.",
    "We offer a hair spa combined with a head massage.",
    "Our salon provides a hair spa followed by a head massage.",
    "Skyra Unisex Salon offers a hair spa along with a head massage.",
])
def test_natural_linking_sentences_with_grounded_services_pass(sentence):
    assert _check(_with(sentence), services=_SPA_AND_MASSAGE) == _PASS


@pytest.mark.parametrize("sentence", [
    "We offer a hair spa paired with balayage.",
    "We offer a hair spa combined with microblading.",
    "Our salon provides a hair spa followed by microblading.",
])
def test_natural_linking_sentences_with_an_unsupported_service_are_rejected(sentence):
    assert _check(_with(sentence), services=_SPA_AND_MASSAGE) == _REJECT


def test_a_linking_word_is_never_reported_as_an_ungrounded_token():
    tokens = unsupported_service_diagnostics(
        _parsed(_with("We offer hair spa paired with balayage.")), _input(services=_SPA_AND_MASSAGE)
    )
    assert tokens == ("balayage",)


def test_standalone_with_is_unchanged_and_still_ends_the_claim():
    # Pre-existing boundary behaviour, pinned (not widened or narrowed by GMB-13C).
    assert _check(_with("We offer hair spa with balayage."), services=_SPA_AND_MASSAGE) == _PASS
    assert _check(_with("We offer hair spa designed for balayage lovers."), services=_SPA_AND_MASSAGE) == _PASS


def test_the_six_word_window_is_unchanged_and_the_consumed_preposition_takes_no_slot():
    # hair, spa, paired, head, massage, balayage = 6 words: "with" took no slot,
    # so the sixth word is still judged.
    assert _check(_with("We offer hair spa paired with head massage balayage."),
                  services=_SPA_AND_MASSAGE) == _REJECT
    # ...and a seventh word is still outside the window, exactly as before.
    assert _check(_with("We offer hair spa paired with head massage and balayage."),
                  services=_SPA_AND_MASSAGE) == _PASS


def test_only_a_with_or_by_directly_after_the_link_is_consumed():
    assert _check(_with("We offer hair spa paired gently with balayage."), services=_SPA_AND_MASSAGE) == _REJECT


# ======================================================================
# GMB-13D: "access to" links like P-1's linking words (production 2026-10-12:
# a grounded claim rejected on the token "access")
# ======================================================================
_SPA_TREATMENT = [BusinessService(name="Hair Spa Treatment")]


def test_easy_access_to_a_grounded_service_passes():
    assert _check(_with("We offer easy access to a hair spa."), services=_SPA_AND_MASSAGE) == _PASS


def test_provides_access_to_a_grounded_service_passes():
    assert _check(_with("Our salon provides access to expert hair spa treatments."),
                  services=_SPA_TREATMENT) == _PASS


@pytest.mark.parametrize("sentence", [
    "We offer access to balayage.",
    "We offer easy access to microblading.",
    "Our salon provides access to balayage and hair spa.",
])
def test_access_to_an_unsupported_service_is_rejected(sentence):
    assert _check(_with(sentence), services=_SPA_AND_MASSAGE) == _REJECT


def test_access_to_reports_only_the_unsupported_service_token():
    tokens = unsupported_service_diagnostics(
        _parsed(_with("We offer easy access to microblading.")), _input(services=_SPA_AND_MASSAGE)
    )
    assert tokens == ("microblading",)


def test_wheelchair_access_still_rejects_wheelchair():
    body = _with("We offer wheelchair access.")
    assert _check(body, services=_SPA_AND_MASSAGE) == _REJECT
    assert unsupported_service_diagnostics(_parsed(body), _input(services=_SPA_AND_MASSAGE)) == ("wheelchair",)


def test_a_to_not_directly_after_a_linking_word_still_ends_the_claim():
    # Pre-existing boundary behaviour, pinned: the words after this "to" are not judged.
    assert _check(_with("We offer hair spa to balayage lovers."), services=_SPA_AND_MASSAGE) == _PASS
    # ...and a "to" separated from "access" is not consumed: it still ends the claim,
    # so "balayage" after it stays unjudged (consuming it would reject).
    assert _check(_with("We offer access easy to balayage."), services=_SPA_AND_MASSAGE) == _PASS


def test_access_to_takes_one_slot_and_to_takes_none():
    # easy, access, hair, spa, head, balayage = 6: "to" took no slot, so the sixth word is judged.
    assert _check(_with("We offer easy access to hair spa head balayage."), services=_SPA_AND_MASSAGE) == _REJECT

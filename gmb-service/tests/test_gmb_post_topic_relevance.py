"""GMB-12G-1: manual-topic relevance (the business-niche guard).

The model's structured `topic_fit` verdict comes back in the SAME text call; the
validator rejects an unrelated MANUAL topic as `unrelated_topic` (terminal: no
fallback provider), the caller gets `GenerationBlockedError(TOPIC_UNRELATED)`,
and a repeat of that exact normalised topic is refused before any AI call.

The "model" here is a fake adapter driven by a fixed verdict table — a stand-in
for the provider's judgement, so every test is deterministic. No network, no
provider, no Google call.
"""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select, update

from app.core.config import get_settings
from app.core.redis import redis_client
from app.db.session import database
from app.models.enums import GmbPostGenerationBlockReason, GmbPostType
from app.models.gmb_location import GmbLocation
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_series import GmbPostSeries, GmbPostSeriesOccurrence
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_post_generation_attempt_repository import GmbPostGenerationAttemptRepository
from app.services.ai.post_input import BusinessService, GMBPostGenerationInput
from app.services.ai.post_prompts import build_post_messages, post_json_schema
from app.services.ai.post_router_generator import RouterGMBPostGenerator
from app.services.ai.post_validation import _grounded_corpus_text, validate_post_output
from app.services.ai.providers.template_post_generator import TemplateGMBPostGenerator
from app.services.gmb_post_generation_service import (
    GenerationBlockedError,
    GmbPostGenerationService,
    manual_topic_identity,
)
from app.workers import post_series_worker
from sendlo_ai import AdapterResult, ProviderPlan, ProviderRouter
from sendlo_shared.exceptions import ExternalServiceException, ValidationException
from tests.conftest import safe_close_redis_client
from tests.series_test_utils import (
    SeededLocation,
    cleanup as cleanup_locations,
    insert_occurrence,
    insert_series,
    seed_location,
    series_settings,
)
from tests.test_gmb_post_substance import _RICH, _SPARSE
from tests.test_gmb_post_topic_source import _HAIR_COLORING, _skyra

pytestmark = pytest.mark.asyncio

TODAY = date.today()
UNRELATED = GmbPostGenerationBlockReason.TOPIC_UNRELATED

# The stand-in for the model's judgement for a Beauty Parlour with no services.
_VERDICTS = {
    "how to learn python": "unrelated",
    "how to learn python programming": "unrelated",
    "restaurant menu ideas": "unrelated",
    "how to repair a car engine": "unrelated",
}


class _VerdictAdapter:
    """A provider: returns a valid post plus the verdict for THIS POST's topic."""

    def __init__(self, name: str = "OPENAI", *, body: str = _SPARSE, extra: dict | None = None) -> None:
        self.name = name
        self.calls = 0
        self.body = body
        self.extra = extra or {}

    async def complete(self, *, model, system, user, max_output_tokens, timeout_seconds, json_schema=None):
        self.calls += 1
        assert json_schema == post_json_schema()  # the real strict schema reaches the provider
        this_post = user.split("THIS POST (the only post-specific facts you may use):\n", 1)[1].split("\n\n", 1)[0]
        topic = json.loads(this_post).get("topic", "")
        parsed = {
            "title": None, "body": self.body, "cta_text": None,
            "topic_fit": _VERDICTS.get((topic or "").strip().lower(), "related"),
            **self.extra,
        }
        return AdapterResult(text=json.dumps(parsed), parsed=parsed, model=model, prompt_tokens=1,
                             completion_tokens=1, finish_reason="stop", request_id="r")


def _router(*adapters) -> RouterGMBPostGenerator:
    plans = [ProviderPlan(adapter=a, model="m") for a in adapters]
    return RouterGMBPostGenerator(router=ProviderRouter(plans=plans, per_provider_seconds=15, chain_seconds=45),
                                  max_output_tokens=700)


class _ImageSpy:
    def __init__(self) -> None:
        self.calls = 0

    async def schedule_for_attempt(self, *a, **kw):
        self.calls += 1


def _service(db, generator, *, image=None, **settings) -> GmbPostGenerationService:
    return GmbPostGenerationService(
        db=db, settings=get_settings().model_copy(update=settings),
        location_repo=GmbLocationRepository(db), context_repo=BusinessContextRepository(db),
        attempt_repo=GmbPostGenerationAttemptRepository(db), generator=generator, image_service=image,
    )


async def _gen(svc, loc, topic):
    return await svc.generate(
        user_id=loc.owner_id, location_id=loc.location_id, post_type=GmbPostType.UPDATE,
        topic=topic, details=None, cta_text=None, offer_details=None, event_details=None,
    )


async def _rows(db, loc) -> list[GmbPostGenerationAttempt]:
    return list(await db.scalars(select(GmbPostGenerationAttempt)
                                 .where(GmbPostGenerationAttempt.gmb_location_id == loc.location_id)
                                 .order_by(GmbPostGenerationAttempt.created_at)))


def _input(**kw) -> GMBPostGenerationInput:
    base = dict(post_type=GmbPostType.UPDATE, business_name="Skyra Unisex Salon", category=None, description=None,
                brand_tone=None, brand_instructions=None, topic="Hair coloring", google_category="Beauty Parlour",
                max_chars=1500, topic_is_manual=True)
    base.update(kw)
    return GMBPostGenerationInput(**base)


def _out(body=_SPARSE, *, fit="related", cta=None) -> dict:
    out = {"title": None, "body": body, "cta_text": cta}
    if fit is not None:
        out["topic_fit"] = fit
    return out


# ======================================================================
# 1. STRUCTURED topic_fit — schema, prompt, validator
# ======================================================================
def test_schema_requires_topic_fit_with_two_values():
    schema = post_json_schema()
    assert "topic_fit" in schema["required"] and schema["additionalProperties"] is False
    assert schema["properties"]["topic_fit"]["enum"] == ["related", "unrelated"]


def _topic_fit_section() -> str:
    system, _ = build_post_messages(_input())
    return system.split("TOPIC FIT", 1)[1].split("LOCAL RELEVANCE", 1)[0].replace("\n", " ")


def test_prompt_keeps_legitimate_topics_related_without_exact_service_matching():
    """12G-1, kept by 12G-1.1: relevance is the business DOMAIN, not service-name matching."""
    section = _topic_fit_section()
    for phrase in ("does NOT have to be a listed service", "educational, seasonal, advice", "another industry",
                   "The category is context for this judgement, never the topic itself"):
        assert phrase in section


# ======================================================================
# GMB-12G-1.1: tightened boundary (production false positives:
# marketing agency + "How to learn Python", salon + "what is laravel")
# ======================================================================
def test_permissive_tie_break_is_gone_and_replaced_by_a_cross_domain_rule():
    section = _topic_fit_section()
    assert "When in doubt" not in section
    assert "If the topic clearly belongs to another industry or technical domain, choose \"unrelated\"" in section
    assert "Do not invent an indirect relationship merely to make the topic fit" in section
    assert "genuinely ambiguous topic that could reasonably belong to this business's domain, choose \"related\"" in section


def test_indirect_usefulness_is_explicitly_not_enough():
    section = _topic_fit_section()
    for reason in ("a customer might benefit from it", "the owner could use it internally",
                   "the business could post about it", "indirect connection that would apply to almost any business"):
        assert reason in section


@pytest.mark.parametrize("business,unrelated", [
    ("a salon", ("learning Python", "Laravel programming", "car engine repair", "restaurant menu planning")),
    ("a marketing agency", ("learning Python", "Laravel programming", "car brake repair", "dental hygiene")),
    ("a restaurant", ("Python programming", "dental treatment", "car suspension repair")),
    ("a dentist", ("restaurant menu design", "Python programming", "car repair", "hair colouring")),
])
def test_cross_industry_examples_teach_the_boundary_for_several_business_types(business, unrelated):
    section = _topic_fit_section()
    i = section.index("Examples: ")
    examples = section[i:section.index("- If the topic clearly", i)]
    assert business in examples and all(t in examples for t in unrelated)


def test_legitimate_educational_examples_stay_related():
    section = _topic_fit_section()
    for related in ("hair care for monsoon season", "what to know before colouring your hair",
                    "choosing dishes for a family gathering", "caring for sensitive teeth",
                    "seasonal campaign ideas for local businesses"):
        assert related in section


def test_the_topic_is_never_evidence_of_its_own_relevance_and_context_has_a_priority():
    section = _topic_fit_section()
    assert "The topic is the SUBJECT being judged" in section
    assert "is never evidence that it belongs" in section
    assert "being asked to write about it does not make it fit" in section
    order = [section.index(x) for x in ("`google_category`", "`business_services`", "business category or description")]
    assert order == sorted(order)


def test_the_verdict_is_decided_first_both_in_the_prompt_and_in_the_schema_order():
    """Strict structured output is generated in property order: putting `topic_fit`
    first commits the verdict before a post about the topic is written."""
    assert "decide this FIRST" in _topic_fit_section()
    schema = post_json_schema()
    assert list(schema["properties"])[0] == "topic_fit" and schema["required"][0] == "topic_fit"
    assert set(schema["required"]) == {"topic_fit", "title", "body", "cta_text"}  # same contract, new order


def test_related_manual_topic_passes_and_unrelated_is_rejected():
    assert validate_post_output(_out(fit="related"), _input()) == (True, None)
    assert validate_post_output(_out(fit="unrelated"), _input()) == (False, "unrelated_topic")


def test_manual_topic_without_a_valid_verdict_is_malformed():
    for bad in (None, "maybe", "RELATED", 1):
        assert validate_post_output(_out(fit=bad), _input()) == (False, "malformed_structured_output")


def test_verdict_is_ignored_for_service_and_no_topic_posts():
    for kw in (dict(topic_is_manual=False), dict(topic=None, topic_is_manual=False)):
        assert validate_post_output(_out(fit="unrelated"), _input(**kw)) == (True, None)
        assert validate_post_output(_out(fit=None), _input(**kw)) == (True, None)


def test_relevance_runs_before_every_factual_rule():
    # an off-niche body that would ALSO fail 11E is reported as unrelated first
    # GMB-12G-1.2: including the shape rules (was "shape first" — the production 502 gap)
    assert validate_post_output(_out("Too thin.", fit="unrelated"), _input()) == (False, "unrelated_topic")
    offer = _SPARSE + " Enjoy 20% off every colour this week."
    assert validate_post_output(_out(offer, fit="unrelated"), _input()) == (False, "unrelated_topic")
    assert validate_post_output(_out(offer, fit="related"), _input()) == (False, "unsupported_offer")


# ======================================================================
# 3. GROUNDING is separate from relevance
# ======================================================================
def test_manual_topic_still_grounds_and_relevance_does_not_change_grounding():
    inp = _input(topic="Balayage hair coloring", services=[])
    assert "balayage" in _grounded_corpus_text(inp)  # the topic is still a grounding source
    balayage = _RICH.replace("offers hair coloring", "offers balayage hair coloring")
    assert validate_post_output(_out(balayage), inp) == (True, None)
    # "related" never grounds an ungrounded service claim
    assert validate_post_output(_out(_RICH.replace("offers hair coloring", "offers keratin treatments")),
                                _input(topic="Hair care tips")) == (False, "unsupported_service")


# ======================================================================
# 11. 11E REGRESSION — a "related" manual topic changes no other reason
# ======================================================================
@pytest.mark.parametrize("body,cta", [
    ("Too thin.", None),
    ("Hair color is great. Book today.", None),
    (_SPARSE + " Enjoy 20% off this week.", None),
    (_RICH.replace("offers hair coloring", "offers hair coloring and keratin treatments"), None),
    (_SPARSE + " We have now moved to a new location on Park Street.", None),
    (_SPARSE, "Call or book online today"),
    (_SPARSE, None),
])
def test_existing_reasons_are_identical_for_a_related_manual_topic(body, cta):
    services = [BusinessService(name="Hair Coloring")]
    manual = validate_post_output(_out(body, cta=cta), _input(services=services))
    legacy = validate_post_output({"title": None, "body": body, "cta_text": cta},
                                  _input(services=services, topic_is_manual=False))
    assert manual == legacy


# ======================================================================
# 2 / 12. MANUAL topics end to end — the Skyra production case
# ======================================================================
@pytest.mark.parametrize("topic", ["Hair coloring", "Hair care tips", "Seasonal hair care",
                                   "Wedding beauty preparation", "Choosing a hair colour"])
async def test_legitimate_salon_topics_are_accepted(db_session, topic):
    loc = await _skyra(db_session, service_items=[])
    adapter = _VerdictAdapter()

    row = await _gen(_service(db_session, _router(adapter)), loc, topic)

    assert row.status.value == "SUCCEEDED" and row.topic_kind == "MANUAL" and adapter.calls == 1


async def test_skyra_python_topic_is_rejected_once_then_blocked_before_any_ai_call(db_session, caplog):
    caplog.set_level(logging.INFO)
    loc = await _skyra(db_session, service_items=[])  # Beauty Parlour, 0 Google + 0 owner services
    adapter, image = _VerdictAdapter(), _ImageSpy()
    svc = _service(db_session, _router(adapter), image=image)

    with pytest.raises(GenerationBlockedError) as first:
        await _gen(svc, loc, "How to learn Python")
    assert first.value.block_reason is UNRELATED
    assert isinstance(first.value, ValidationException)  # 422, same family as 11F blocks
    assert adapter.calls == 1 and image.calls == 0
    [row] = await _rows(db_session, loc)
    assert (row.status.value, row.error_kind, row.rejection_reason, row.finish_reason) == (
        "FAILED", "VALIDATION_ERROR", "unrelated_topic", "stop",
    )
    assert row.topic_kind == "MANUAL" and row.image_status is None

    with pytest.raises(GenerationBlockedError) as second:
        await _gen(svc, loc, "How to learn Python")
    assert second.value.block_reason is UNRELATED
    assert adapter.calls == 1 and image.calls == 0  # zero AI and zero image calls
    assert len(await _rows(db_session, loc)) == 1  # no attempt row for the block
    blocked = [r for r in caplog.records if r.getMessage() == "gmb_post_generation.topic_blocked"]
    assert blocked and blocked[-1].reason == "TOPIC_UNRELATED"
    rejected = [r for r in caplog.records if r.getMessage() == "gmb_post_generation.failed"]
    assert rejected and rejected[-1].rejection_reason == "unrelated_topic"


async def test_block_matches_only_the_exact_normalised_topic(db_session):
    loc = await _skyra(db_session, service_items=[])
    adapter = _VerdictAdapter()
    svc = _service(db_session, _router(adapter))
    with pytest.raises(GenerationBlockedError):
        await _gen(svc, loc, "How to learn Python")

    for variant in ("  how to LEARN   python ", "How\tto learn\npython"):
        with pytest.raises(GenerationBlockedError):
            await _gen(svc, loc, variant)
    assert adapter.calls == 1

    # 7. a reworded topic is judged again by the model (not blocked)
    with pytest.raises(GenerationBlockedError):
        await _gen(svc, loc, "How to learn Python programming")
    assert adapter.calls == 2
    row = await _gen(svc, loc, "Python-themed hair art")  # the model decides; here: related
    assert row.status.value == "SUCCEEDED" and adapter.calls == 3


def test_identity_is_the_existing_label_normalisation_casefolded():
    assert manual_topic_identity("  How\tto  learn\x00 Python ") == "how to learn python"
    assert manual_topic_identity("   ") is None and manual_topic_identity(None) is None
    assert manual_topic_identity("Hair colour") != manual_topic_identity("Hair color")  # never fuzzy


async def test_a_block_is_per_location(db_session):
    a = await _skyra(db_session, service_items=[])
    b = await _skyra(db_session, service_items=[])
    adapter = _VerdictAdapter()
    svc = _service(db_session, _router(adapter))
    with pytest.raises(GenerationBlockedError):
        await _gen(svc, a, "How to learn Python")
    with pytest.raises(GenerationBlockedError):
        await _gen(svc, b, "How to learn Python")
    assert adapter.calls == 2  # location B is judged on its own


# ======================================================================
# 8. RECENCY
# ======================================================================
async def test_an_expired_rejection_no_longer_blocks(db_session):
    loc = await _skyra(db_session, service_items=[])
    adapter = _VerdictAdapter()
    svc = _service(db_session, _router(adapter), gmb_post_unrelated_topic_block_days=30)
    with pytest.raises(GenerationBlockedError):
        await _gen(svc, loc, "Restaurant menu ideas")
    [row] = await _rows(db_session, loc)
    row.created_at = row.created_at - timedelta(days=31)
    await db_session.flush()

    with pytest.raises(GenerationBlockedError):
        await _gen(svc, loc, "Restaurant menu ideas")
    assert adapter.calls == 2  # judged again: the old verdict expired


async def test_block_window_zero_disables_only_the_pre_ai_block(db_session):
    loc = await _skyra(db_session, service_items=[])
    adapter = _VerdictAdapter()
    svc = _service(db_session, _router(adapter), gmb_post_unrelated_topic_block_days=0)
    for _ in range(2):
        with pytest.raises(GenerationBlockedError):
            await _gen(svc, loc, "Restaurant menu ideas")
    assert adapter.calls == 2


def test_default_window_is_thirty_days():
    assert get_settings().gmb_post_unrelated_topic_block_days == 30


# ======================================================================
# 4. PROVIDER FALLBACK
# ======================================================================
async def test_unrelated_topic_spends_exactly_one_provider_call(db_session):
    loc = await _skyra(db_session, service_items=[])
    a, b = _VerdictAdapter("OPENAI"), _VerdictAdapter("GEMINI")

    with pytest.raises(GenerationBlockedError):
        await _gen(_service(db_session, _router(a, b)), loc, "How to repair a car engine")
    assert (a.calls, b.calls) == (1, 0)


async def test_other_rejections_keep_their_one_fallback(db_session):
    loc = await _skyra(db_session, service_items=[])
    a = _VerdictAdapter("OPENAI", body=_SPARSE + " Enjoy 20% off this week.")
    b = _VerdictAdapter("GEMINI", body=_SPARSE + " Enjoy 20% off this week.")

    with pytest.raises(ExternalServiceException):
        await _gen(_service(db_session, _router(a, b)), loc, "Hair coloring")
    assert (a.calls, b.calls) == (1, 1)
    [row] = await _rows(db_session, loc)
    assert row.rejection_reason == "unsupported_offer"


# ======================================================================
# 5. TEMPLATE provider
# ======================================================================
async def test_template_generator_reports_related_and_never_blocks(db_session):
    loc = await _skyra(db_session, service_items=[])
    gen = TemplateGMBPostGenerator()
    result = await gen.generate(_input(topic="How to learn Python"))
    assert result.topic_fit == "related"
    row = await _gen(_service(db_session, gen), loc, "How to learn Python")
    assert row.status.value == "SUCCEEDED" and row.provider == "template"


# ======================================================================
# 10. IMAGE — an unrelated topic never reaches image generation
# ======================================================================
async def test_related_topic_still_schedules_its_image(db_session):
    loc = await _skyra(db_session, service_items=[])
    image = _ImageSpy()
    await _gen(_service(db_session, _router(_VerdictAdapter()), image=image), loc, "Hair coloring")
    assert image.calls == 1


# ======================================================================
# AUTO service topics need no verdict
# ======================================================================
async def test_auto_service_topic_ignores_the_verdict(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    adapter = _VerdictAdapter(extra={"topic_fit": "unrelated"})  # even a wrong verdict is ignored

    row = await _gen(_service(db_session, _router(adapter)), loc, None)
    assert row.status.value == "SUCCEEDED" and row.topic_kind == "GOOGLE_SERVICE_FREE_FORM"


# ======================================================================
# API contract
# ======================================================================
def test_block_error_item_carries_the_block_reason():
    err = GenerationBlockedError("x", block_reason=UNRELATED)
    assert err.errors == [{"code": "VALIDATION_ERROR", "message": "x", "block_reason": "TOPIC_UNRELATED"}]
    assert err.status_code == 422


# ======================================================================
# Adapters — every configured adapter carries and parses the new field
# ======================================================================
@pytest.mark.parametrize("fit", ["related", "unrelated"])
async def test_openai_compatible_adapters_parse_topic_fit(fit):
    pytest.importorskip("openai")
    from sendlo_ai.providers.openai_adapter import OpenAIAdapter, XAIAdapter

    for cls in (OpenAIAdapter, XAIAdapter):
        payload = json.dumps({"title": None, "body": _SPARSE, "cta_text": None, "topic_fit": fit})
        seen = {}

        async def create(**kwargs):
            seen.update(kwargs)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=payload), finish_reason="stop")],
                usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1), model="m", id="r",
            )

        adapter = cls(api_key="sk-test-DUMMY")
        adapter._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        res = await adapter.complete(model="m", system="s", user="u", max_output_tokens=10, timeout_seconds=5,
                                     json_schema=post_json_schema())
        assert seen["response_format"]["json_schema"]["schema"]["properties"]["topic_fit"]["enum"] == [
            "related", "unrelated"]
        assert res.parsed["topic_fit"] == fit


@pytest.mark.parametrize("fit", ["related", "unrelated"])
async def test_gemini_adapter_parses_topic_fit(fit):
    pytest.importorskip("google.genai")
    from sendlo_ai.providers.gemini_adapter import GeminiAdapter

    payload = json.dumps({"title": None, "body": _SPARSE, "cta_text": None, "topic_fit": fit})
    seen = {}

    async def generate_content(*, model, contents, config):
        seen["config"] = config
        return SimpleNamespace(candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="STOP"))],
                               text=payload, usage_metadata=SimpleNamespace(prompt_token_count=1,
                                                                            candidates_token_count=1),
                               model_version="g", response_id="r")

    adapter = GeminiAdapter(api_key="gem-DUMMY")
    adapter._client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))
    res = await adapter.complete(model="g", system="s", user="u", max_output_tokens=10, timeout_seconds=5,
                                 json_schema=post_json_schema())
    assert seen["config"].response_json_schema["required"][0] == "topic_fit"  # GMB-12G-1.1: decided first
    assert res.parsed["topic_fit"] == fit


# ======================================================================
# 9. SERIES (real committed Postgres)
# ======================================================================
@pytest_asyncio.fixture
async def created():
    rows: list[SeededLocation] = []
    yield rows
    async with database.session_scope() as session:
        await cleanup_locations(session, *rows)
    await database.dispose()
    await safe_close_redis_client(redis_client)


async def _seed_series(created, *, topic, occurrences, service_items=None, mode="MANUAL"):
    async with database.session_scope() as session:
        loc = await seed_location(session, service_items=service_items)
        await session.execute(update(GmbLocation).where(GmbLocation.id == loc.location_id)
                              .values(primary_category_name="Beauty Parlour"))
        series = await insert_series(session, loc, start_date=TODAY + timedelta(days=1), topic_mode=mode, topic=topic)
        occs = [await insert_occurrence(session, series, TODAY + timedelta(days=1 + i)) for i in range(occurrences)]
    created.append(loc)
    return loc, series, occs


def _series_settings(**kw):
    return series_settings(gmb_post_series_min_generation_lead_seconds=60, gmb_post_series_horizon_days=0, **kw)


async def _occ(occ_id) -> GmbPostSeriesOccurrence:
    async with database.session_scope() as session:
        return await session.get(GmbPostSeriesOccurrence, occ_id)


async def test_manual_series_unrelated_topic_fails_without_retry_and_repeats_are_free(created):
    loc, series, occs = await _seed_series(created, topic="How to learn Python", occurrences=2)
    adapter = _VerdictAdapter()
    settings = _series_settings()

    await post_series_worker.run_once(settings=settings, generator=_router(adapter))
    first = await _occ(occs[0].id)
    assert (first.status, first.generation_block_reason, first.failure_reason) == (
        "GENERATION_FAILED", "TOPIC_UNRELATED", "GENERATION_FAILED",
    )  # no GENERATION_RETRY for a deterministic verdict
    assert "related to your business" in first.failure_message
    assert adapter.calls == 1

    await post_series_worker.run_once(settings=settings, generator=_router(adapter))
    second = await _occ(occs[1].id)
    assert (second.status, second.generation_block_reason) == ("GENERATION_FAILED", "TOPIC_UNRELATED")
    assert adapter.calls == 1  # blocked before any AI call
    async with database.session_scope() as session:
        s = await session.get(GmbPostSeries, series.id)
        rows = list(await session.scalars(select(GmbPostGenerationAttempt).where(
            GmbPostGenerationAttempt.gmb_location_id == loc.location_id)))
    assert s.consecutive_failures == 2  # the breaker counts both, exactly like any GENERATION_FAILED
    assert [r.rejection_reason for r in rows] == ["unrelated_topic"]  # one AI rejection, no row for the block


async def test_manual_series_related_topic_and_auto_series_are_unchanged(created):
    _loc, _s, [occ] = await _seed_series(created, topic="Seasonal hair care", occurrences=1)
    _loc2, _s2, [auto_occ] = await _seed_series(created, topic=None, mode="AUTO", occurrences=1,
                                                service_items=[_HAIR_COLORING])
    adapter = _VerdictAdapter()

    await post_series_worker.run_once(settings=_series_settings(), generator=_router(adapter))

    for o in (occ, auto_occ):
        got = await _occ(o.id)
        assert (got.status, got.generation_block_reason) == ("AWAITING_APPROVAL", None)


async def test_series_create_and_edit_refuse_only_a_known_unrelated_topic(created):
    from tests.series_test_utils import graph

    loc, series, _ = await _seed_series(created, topic="Seasonal hair care", occurrences=0)
    async with database.session_scope() as session:
        await GmbPostGenerationAttemptRepository(session).create(
            gmb_location_id=loc.location_id, post_type=GmbPostType.UPDATE, status="FAILED",
            error_kind="VALIDATION_ERROR", rejection_reason="unrelated_topic", topic_kind="MANUAL",
            topic_label="Restaurant menu ideas", input_hash="h", input_snapshot={},
        )
    data = dict(frequency_unit="WEEK", interval=1, weekdays=["MON"], local_time="09:00", time_zone="UTC",
                start_date=TODAY + timedelta(days=2))
    async with database.session_scope() as session:
        svc = await graph(session)
        with pytest.raises(GenerationBlockedError) as exc:
            await svc.create(user_id=loc.owner_id, location_id=loc.location_id,
                             data={**data, "template": {"topic_mode": "MANUAL", "topic": " restaurant MENU ideas"}})
        assert exc.value.block_reason is UNRELATED
        # an unknown topic is never judged at creation (no AI call here)
        ok = await svc.create(user_id=loc.owner_id, location_id=loc.location_id,
                              data={**data, "template": {"topic_mode": "MANUAL", "topic": "Learn to cook pasta"}})
        assert ok.topic == "Learn to cook pasta"
        with pytest.raises(GenerationBlockedError):
            await svc.update(user_id=loc.owner_id, series_id=series.id, version=series.version,
                             changes={"template": {"topic": "Restaurant menu ideas"}})


def test_real_model_benchmark_matrix_is_complete_and_balanced():
    """GMB-12G-1.1: the fixed matrix the opt-in real-model benchmark runs."""
    from tests.topic_relevance_matrix import (
        AMBIGUOUS_CASES, BUSINESSES, HARD_NEGATIVE_NUMBERS, RELATED, REQUIRED_CASES, UNRELATED,
    )

    assert len(REQUIRED_CASES) == 32 and len({c.number for c in REQUIRED_CASES + AMBIGUOUS_CASES}) == 36
    for business in BUSINESSES:
        mine = [c for c in REQUIRED_CASES if c.business == business]
        assert sum(c.expected == RELATED for c in mine) == 4 and sum(c.expected == UNRELATED for c in mine) == 4
    by_number = {c.number: c for c in REQUIRED_CASES}
    assert all(by_number[n].expected == UNRELATED for n in HARD_NEGATIVE_NUMBERS)
    production_failures = {("marketing", "How to learn Python"), ("salon", "What is Laravel")}
    assert production_failures <= {(c.business, c.topic) for c in REQUIRED_CASES if c.number in HARD_NEGATIVE_NUMBERS}
    assert all(c.ambiguous for c in AMBIGUOUS_CASES)



# ======================================================================
# GMB-12G-1.2: validation ORDER — structured validity > manual relevance >
# existing content rules. Production: "How to learn Python" at a marketing agency
# came back with a >1500-char body and was rejected `too_long` (502, no
# `unrelated_topic`, no repeat block) before the verdict was ever read.
# ======================================================================
_PYTHON = "How to learn Python"
_LONG = ("Learning Python step by step is a rewarding journey for beginners. " * 40).strip()  # > 1500 chars


def _py(**kw) -> GMBPostGenerationInput:
    return _input(topic=_PYTHON, google_category="Marketing agency", business_name="Druve Media", **kw)


@pytest.mark.parametrize("body", [_LONG, "Too thin.", "", "   ", "Learn\x01Python\x02now and enjoy the journey."],
                         ids=["too_long", "too_short", "empty", "blank", "control_chars"])
def test_an_unrelated_verdict_wins_over_every_content_shape_rule(body):
    assert len(_LONG) > 1500
    assert validate_post_output(_out(body, fit="unrelated"), _py()) == (False, "unrelated_topic")


@pytest.mark.parametrize("fit", [None, "maybe", "RELATED", 1, ""], ids=["missing", "maybe", "upper", "int", "blank"])
def test_a_missing_or_invalid_verdict_is_still_malformed_even_with_a_bad_body(fit):
    assert validate_post_output(_out(_LONG, fit=fit), _py()) == (False, "malformed_structured_output")


def test_a_non_string_body_is_still_malformed_before_any_verdict():
    assert validate_post_output({"title": None, "body": None, "cta_text": None, "topic_fit": "unrelated"}, _py()) == (
        False, "malformed_structured_output")
    assert validate_post_output("not a dict", _py()) == (False, "malformed_structured_output")


@pytest.mark.parametrize("body,reason", [
    (_LONG, "too_long"), ("Too thin.", "too_short"), ("", "empty"),
    ("Learn\x01Python\x02now and enjoy the journey.", "control_chars"),
], ids=["too_long", "too_short", "empty", "control_chars"])
def test_a_related_verdict_keeps_every_existing_shape_rejection(body, reason):
    assert validate_post_output(_out(body, fit="related"), _input()) == (False, reason)


@pytest.mark.parametrize("body,reason", [(_LONG, "too_long"), ("Too thin.", "too_short"), ("", "empty")])
def test_service_and_auto_topics_are_unchanged_by_the_reordering(body, reason):
    for fit in (None, "unrelated", "related"):  # the verdict is ignored for non-manual topics
        assert validate_post_output(_out(body, fit=fit), _input(topic_is_manual=False)) == (False, reason)


async def test_production_case_unrelated_plus_oversized_body_is_terminal_blocked_and_imageless(db_session):
    """End to end: one provider call, `unrelated_topic` (not too_long), no fallback,
    no image; the exact repeat is then blocked before any AI call."""
    loc = await _skyra(db_session, service_items=[])
    a = _VerdictAdapter("OPENAI", body=_LONG)
    b = _VerdictAdapter("GEMINI", body=_LONG)
    image = _ImageSpy()
    svc = _service(db_session, _router(a, b), image=image)

    with pytest.raises(GenerationBlockedError) as first:
        await _gen(svc, loc, _PYTHON)
    assert first.value.block_reason is UNRELATED
    assert (a.calls, b.calls, image.calls) == (1, 0, 0)
    [row] = await _rows(db_session, loc)
    assert (row.rejection_reason, row.error_kind, row.image_status) == ("unrelated_topic", "VALIDATION_ERROR", None)

    with pytest.raises(GenerationBlockedError) as repeat:
        await _gen(svc, loc, "  how to LEARN   python ")
    assert repeat.value.block_reason is UNRELATED
    assert (a.calls, b.calls, image.calls) == (1, 0, 0)
    assert len(await _rows(db_session, loc)) == 1  # no row for the pre-AI block


async def test_a_related_topic_with_an_oversized_body_keeps_its_normal_fallback(db_session):
    loc = await _skyra(db_session, service_items=[])
    a = _VerdictAdapter("OPENAI", body=_LONG)
    b = _VerdictAdapter("GEMINI", body=_LONG)
    image = _ImageSpy()

    with pytest.raises(ExternalServiceException):
        await _gen(_service(db_session, _router(a, b), image=image), loc, "Hair coloring")
    assert (a.calls, b.calls, image.calls) == (1, 1, 0)  # unchanged: one extra provider, then stop
    [row] = await _rows(db_session, loc)
    assert row.rejection_reason == "too_long"

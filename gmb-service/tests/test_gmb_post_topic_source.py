"""GMB-11C: post topic source + service context.

The production audit showed every AUTO Skyra draft used the Google primary
category ("Beauty Parlour") as its topic, so every post was the same generic
"about the salon" article, and the location's services never reached the
model. These tests pin the corrected contract:

  * topic = manual > least-recently-used Google service > none — the category
    is LOCATION context, never the topic;
  * automatic recurring generation refuses (before any AI call) when no topic
    exists; an owner's interactive request keeps `topic` optional;
  * eligible services reach `GMBPostGenerationInput.services` and the prompt
    as grounded business facts, separate from the category and the topic.

Fake generators only — no provider, no Google call.
"""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select, update

from app.core.config import get_settings
from app.core.redis import redis_client
from app.db.session import database
from app.models.enums import GmbPostType
from app.models.gmb_location import GmbLocation
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_series import GmbPostSeriesOccurrence
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_post_generation_attempt_repository import GmbPostGenerationAttemptRepository
from app.services.ai.post_input import BusinessService, GMBPostGenerationInput, GMBPostGenerationResult
from app.services.ai.post_prompts import build_post_messages
from app.services.ai.post_validation import validate_post_output
from app.services.gmb_post_generation_service import GmbPostGenerationService
from app.services.post_topic_selection import (
    TOPIC_KIND_GOOGLE_SERVICE_FREE_FORM,
    TOPIC_KIND_GOOGLE_SERVICE_STRUCTURED,
    TOPIC_KIND_MANUAL,
    TOPIC_KIND_NONE,
    free_form_topic_key,
)
from app.workers import post_series_worker
from sendlo_shared.exceptions import ValidationException
from tests.conftest import safe_close_redis_client
from tests.series_test_utils import (
    DistinctTextGenerator,
    SeededLocation,
    cleanup as cleanup_locations,
    insert_occurrence,
    insert_series,
    seed_location,
    series_settings,
)
from tests.test_gmb_post_substance import _RICH, _SPARSE

pytestmark = pytest.mark.asyncio

_SKYRA = "Skyra Unisex Salon"
_CATEGORY = "Beauty Parlour"
_HAIR_COLORING = {"kind": "free_form", "category": "categories/gcid:beauty_salon", "display_name": "Hair coloring"}
_KERATIN = {
    "kind": "structured", "service_type_id": "job_type_id:keratin", "display_name": "Keratin treatment",
    "resolved": True, "description": "Smoothing treatment for frizz-prone hair",
}
_UNRESOLVED = {"kind": "structured", "service_type_id": "job_type_id:opaque", "resolved": False}


class RecordingGenerator:
    def __init__(self) -> None:
        self.calls = 0
        self.inputs: list[GMBPostGenerationInput] = []

    async def generate(self, inputs: GMBPostGenerationInput) -> GMBPostGenerationResult:
        self.calls += 1
        self.inputs.append(inputs)
        return GMBPostGenerationResult(
            title=None, body=f"Post {self.calls}", cta_text=None,
            provider="fake", model="fake-1", prompt_tokens=1, completion_tokens=1,
        )


async def _skyra(db_session, *, service_items) -> SeededLocation:
    loc = await seed_location(db_session, service_items=service_items)
    await db_session.execute(
        update(GmbLocation).where(GmbLocation.id == loc.location_id).values(
            display_name=_SKYRA, primary_category_name=_CATEGORY,
        )
    )
    await db_session.flush()
    return loc


def _service(db_session, generator) -> GmbPostGenerationService:
    return GmbPostGenerationService(
        db=db_session, settings=get_settings(),
        location_repo=GmbLocationRepository(db_session), context_repo=BusinessContextRepository(db_session),
        attempt_repo=GmbPostGenerationAttemptRepository(db_session), generator=generator,
    )


async def _generate(db_session, loc, generator, *, topic=None, require_topic=False):
    return await _service(db_session, generator).generate(
        user_id=loc.owner_id, location_id=loc.location_id, post_type=GmbPostType.UPDATE,
        topic=topic, details=None, cta_text=None, offer_details=None, event_details=None,
        require_topic=require_topic,
    )


# ======================================================================
# SKYRA-EQUIVALENT: category, no services
# ======================================================================
async def test_skyra_no_services_never_selects_the_category_as_topic(db_session):
    loc = await _skyra(db_session, service_items=[])
    gen = RecordingGenerator()

    row = await _generate(db_session, loc, gen)  # interactive: topic stays optional

    assert row.topic_kind == TOPIC_KIND_NONE and row.topic_label is None
    [inp] = gen.inputs
    assert inp.topic is None
    assert inp.google_category == _CATEGORY  # still context
    assert inp.services == []


async def test_skyra_no_services_automatic_generation_refuses_before_any_ai_call(db_session):
    loc = await _skyra(db_session, service_items=[])
    gen = RecordingGenerator()

    with pytest.raises(ValidationException):
        await _generate(db_session, loc, gen, require_topic=True)

    assert gen.calls == 0
    rows = await db_session.scalars(
        select(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.gmb_location_id == loc.location_id)
    )
    assert list(rows) == []  # no FAILED row, no generic post


async def test_skyra_with_hair_coloring_service_selects_it_and_keeps_category_separate(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    gen = RecordingGenerator()

    row = await _generate(db_session, loc, gen, require_topic=True)

    assert row.topic_kind == TOPIC_KIND_GOOGLE_SERVICE_FREE_FORM
    assert row.topic_label == "Hair coloring"
    assert row.topic_key == free_form_topic_key("categories/gcid:beauty_salon", "Hair coloring")
    [inp] = gen.inputs
    assert inp.google_category == _CATEGORY
    assert inp.topic == "Hair coloring"
    assert inp.services == [BusinessService(name="Hair coloring")]
    assert row.input_snapshot["services_count"] == 1


# ======================================================================
# MANUAL TOPICS
# ======================================================================
async def test_manual_topic_wins_even_with_no_services_and_automatic_generation(db_session):
    loc = await _skyra(db_session, service_items=[])
    gen = RecordingGenerator()

    row = await _generate(db_session, loc, gen, topic="Hair Color", require_topic=True)

    assert (row.topic_kind, row.topic_label) == (TOPIC_KIND_MANUAL, "Hair Color")
    assert gen.inputs[0].topic == "Hair Color" and gen.inputs[0].services == []


async def test_owner_may_explicitly_choose_the_category_as_a_manual_topic(db_session):
    loc = await _skyra(db_session, service_items=[])
    gen = RecordingGenerator()

    row = await _generate(db_session, loc, gen, topic=_CATEGORY, require_topic=True)

    assert (row.topic_kind, row.topic_label) == (TOPIC_KIND_MANUAL, _CATEGORY)


# ======================================================================
# SERVICE INPUT
# ======================================================================
async def test_multiple_services_selected_first_descriptions_kept_unresolved_excluded(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING, _UNRESOLVED, _KERATIN])
    gen = RecordingGenerator()

    first = await _generate(db_session, loc, gen)
    await db_session.flush()
    second = await _generate(db_session, loc, gen)

    # existing least-recently-used rotation is unchanged
    assert {first.topic_label, second.topic_label} == {"Hair coloring", "Keratin treatment"}
    assert second.topic_kind in (TOPIC_KIND_GOOGLE_SERVICE_FREE_FORM, TOPIC_KIND_GOOGLE_SERVICE_STRUCTURED)
    keratin = BusinessService(name="Keratin treatment", description="Smoothing treatment for frizz-prone hair")
    for inp in gen.inputs:
        assert inp.services[0].name == inp.topic  # the selected service is always first
        assert set(inp.services) == {BusinessService(name="Hair coloring"), keratin}


async def test_service_list_is_bounded_and_never_drops_the_selected_service(db_session):
    many = [
        {"kind": "free_form", "category": "categories/gcid:beauty_salon", "display_name": f"Service {i:02d}"}
        for i in range(40)
    ]
    loc = await _skyra(db_session, service_items=many)
    gen = RecordingGenerator()

    await _generate(db_session, loc, gen, topic=None)

    [inp] = gen.inputs
    assert len(inp.services) == 25
    assert inp.services[0].name == inp.topic


def test_existing_callers_without_services_default_to_an_empty_list():
    inp = GMBPostGenerationInput(
        post_type=GmbPostType.UPDATE, business_name=_SKYRA, category=None, description=None,
        brand_tone=None, brand_instructions=None,
    )
    assert inp.services == []


# ======================================================================
# PROMPT: category vs topic vs services
# ======================================================================
def _input(**overrides) -> GMBPostGenerationInput:
    defaults = dict(
        post_type=GmbPostType.UPDATE, business_name=_SKYRA, category=None, description=None,
        brand_tone=None, brand_instructions=None, topic="Hair Color", google_category=_CATEGORY,
        address="12 Park Street, Kolkata, West Bengal, 700016, IN", max_chars=1500,
    )
    defaults.update(overrides)
    return GMBPostGenerationInput(**defaults)


def _json_after(text: str, marker: str) -> dict:
    start = text.index("{", text.index(marker))
    obj, _ = json.JSONDecoder().raw_decode(text, start)
    return obj


def test_prompt_carries_category_topic_and_services_in_separate_places():
    services = [
        BusinessService(name="Hair coloring"),
        BusinessService(name="Keratin treatment", description="Smoothing"),
    ]
    system, user = build_post_messages(_input(topic="Hair coloring", services=services))

    assert _json_after(user, "LOCATION (")["google_category"] == _CATEGORY
    assert _json_after(user, "THIS POST")["topic"] == "Hair coloring"
    assert _json_after(user, "BUSINESS CONTEXT")["business_services"] == [
        {"name": "Hair coloring"}, {"name": "Keratin treatment", "description": "Smoothing"},
    ]
    lowered = system.lower()
    assert "what type of business this is" in lowered and "never the subject of the post" in lowered
    assert "`business_services` lists the services the business is actually known to provide" in lowered
    assert "may be presented as something the business offers" in lowered


def test_prompt_without_services_has_no_services_block():
    _, user = build_post_messages(_input())
    assert "business_services" not in _json_after(user, "BUSINESS CONTEXT")


# ======================================================================
# FACTUALITY
# ======================================================================
def test_hair_color_without_services_still_cannot_claim_specific_techniques():
    for claim in ("offers balayage and highlights.", "offers global color.", "offers Olaplex treatments."):
        body = _SPARSE.replace("At Skyra Unisex Salon in Kolkata, you can", f"Skyra Unisex Salon {claim} You can")
        assert validate_post_output({"title": None, "body": body, "cta_text": None}, _input()) == (
            False, "unsupported_service",
        )


def test_supplied_hair_coloring_service_grounds_a_hair_coloring_claim():
    inp = _input(services=[BusinessService(name="Hair coloring")])
    assert "offers hair coloring" in _RICH
    assert validate_post_output({"title": None, "body": _RICH, "cta_text": None}, inp) == (True, None)


def test_supplied_hair_coloring_service_does_not_authorize_balayage():
    inp = _input(services=[BusinessService(name="Hair coloring")])
    body = _RICH.replace("offers hair coloring", "offers hair coloring and balayage")
    assert validate_post_output({"title": None, "body": body, "cta_text": None}, inp) == (False, "unsupported_service")


def test_a_service_description_is_itself_grounding():
    inp = _input(services=[BusinessService(name="Hair coloring", description="Root touch-ups, balayage")])
    body = _RICH.replace("offers hair coloring", "offers hair coloring and balayage")
    assert validate_post_output({"title": None, "body": body, "cta_text": None}, inp) == (True, None)


def test_general_topic_education_remains_possible_with_sparse_context():
    assert validate_post_output({"title": None, "body": _SPARSE, "cta_text": None}, _input(services=[])) == (True, None)


# ======================================================================
# SERIES (real committed Postgres, same posture as test_gmb_post_series_worker.py)
# ======================================================================
TODAY = date.today()


class _RecordingDistinct(DistinctTextGenerator):
    def __init__(self) -> None:
        super().__init__()
        self.inputs: list[GMBPostGenerationInput] = []

    async def generate(self, inputs):
        self.inputs.append(inputs)
        return await super().generate(inputs)


@pytest_asyncio.fixture
async def created():
    rows: list[SeededLocation] = []
    yield rows
    async with database.session_scope() as session:
        await cleanup_locations(session, *rows)
    await database.dispose()
    await safe_close_redis_client(redis_client)


async def _seed_series(created, *, service_items, occurrences=1, **series_fields):
    async with database.session_scope() as session:
        loc = await seed_location(session, service_items=service_items)
        await session.execute(
            update(GmbLocation).where(GmbLocation.id == loc.location_id).values(primary_category_name=_CATEGORY)
        )
        series = await insert_series(session, loc, start_date=TODAY + timedelta(days=1), **series_fields)
        occs = [await insert_occurrence(session, series, TODAY + timedelta(days=1 + i)) for i in range(occurrences)]
    created.append(loc)
    return loc, occs


def _settings():
    return series_settings(gmb_post_series_min_generation_lead_seconds=60, gmb_post_series_horizon_days=0)


async def _attempts(loc) -> list[GmbPostGenerationAttempt]:
    async with database.session_scope() as session:
        return list(await session.scalars(
            select(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.gmb_location_id == loc.location_id)
            .order_by(GmbPostGenerationAttempt.created_at)
        ))


async def _occ(occ_id) -> GmbPostSeriesOccurrence:
    async with database.session_scope() as session:
        return await session.get(GmbPostSeriesOccurrence, occ_id)


async def test_auto_series_with_services_generates_service_topics_that_rotate(created):
    loc, occs = await _seed_series(created, service_items=[_HAIR_COLORING, _KERATIN], occurrences=2)
    gen = _RecordingDistinct()

    await post_series_worker.run_once(settings=_settings(), generator=gen)
    await post_series_worker.run_once(settings=_settings(), generator=gen)  # per-location cap: one per pass

    rows = await _attempts(loc)
    assert len(rows) == 2
    assert {r.topic_label for r in rows} == {"Hair coloring", "Keratin treatment"}
    assert all(r.topic_kind != "GOOGLE_PRIMARY_CATEGORY" for r in rows)
    assert all(i.google_category == _CATEGORY and len(i.services) == 2 for i in gen.inputs)
    assert {(await _occ(o.id)).status for o in occs} == {"AWAITING_APPROVAL"}


async def test_auto_series_without_services_never_falls_back_to_the_category(created):
    loc, [occ] = await _seed_series(created, service_items=None)
    gen = _RecordingDistinct()

    await post_series_worker.run_once(settings=_settings(), generator=gen)

    assert gen.calls == 0  # refused before any AI call
    assert await _attempts(loc) == []
    fresh = await _occ(occ.id)
    # the existing bounded retry path, exactly like any other generation failure
    assert fresh.status == "PENDING_GENERATION"
    assert fresh.failure_reason == "GENERATION_RETRY"
    # GMB-11F: the refusal is reported structurally, never as a raw exception name
    assert fresh.generation_block_reason == "NO_TOPIC_AVAILABLE"
    assert "ValidationException" not in (fresh.failure_message or "")


async def test_manual_series_topic_is_unchanged_without_services(created):
    loc, [occ] = await _seed_series(created, service_items=None, topic_mode="MANUAL", topic="Hair Color")
    gen = _RecordingDistinct()

    await post_series_worker.run_once(settings=_settings(), generator=gen)

    [row] = await _attempts(loc)
    assert (row.topic_kind, row.topic_label, row.topic_key) == (TOPIC_KIND_MANUAL, "Hair Color", None)
    assert gen.inputs[0].topic == "Hair Color" and gen.inputs[0].services == []
    assert (await _occ(occ.id)).status == "AWAITING_APPROVAL"


async def test_series_topic_provenance_identifies_the_selected_service(created):
    loc, _ = await _seed_series(created, service_items=[_KERATIN])
    gen = _RecordingDistinct()

    await post_series_worker.run_once(settings=_settings(), generator=gen)

    [row] = await _attempts(loc)
    assert (row.topic_kind, row.topic_key, row.topic_label) == (
        TOPIC_KIND_GOOGLE_SERVICE_STRUCTURED, "job_type_id:keratin", "Keratin treatment",
    )
    assert gen.inputs[0].services == [
        BusinessService(name="Keratin treatment", description="Smoothing treatment for frizz-prone hair")
    ]

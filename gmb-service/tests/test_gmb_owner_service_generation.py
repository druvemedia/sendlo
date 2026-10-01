"""GMB-11G integration: owner services in generation, grounding, the 11F no-topic
rule and recurring series. Fake generators only — no provider, no Google call."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import event, select, update

from app.core.redis import redis_client
from app.db.session import database
from app.models.enums import GmbPostType
from app.models.gmb_location import GmbLocation
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.repositories.gmb_owner_service_repository import GmbOwnerServiceRepository
from app.services.ai.post_input import BusinessService, GMBPostGenerationInput, RecentPost
from app.services.ai.post_validation import validate_post_output
from app.services.gmb_post_generation_service import GenerationBlockedError
from app.workers import post_series_worker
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
from tests.test_gmb_post_topic_source import _HAIR_COLORING, RecordingGenerator, _generate, _skyra

pytestmark = pytest.mark.asyncio

TODAY = date.today()


async def _add_owner(db, loc, *items: tuple[str, str | None], active: bool = True):
    rows = await GmbOwnerServiceRepository(db).create_many(gmb_location_id=loc.location_id, items=list(items))
    if not active:
        for r in rows:
            r.active = False
        await db.flush()
    return rows


# ======================================================================
# GENERATION
# ======================================================================
async def test_owner_service_becomes_the_topic_with_owner_identity(db_session):
    loc = await _skyra(db_session, service_items=[])
    await _add_owner(db_session, loc, ("Hair Coloring", "Root touch-ups and full colour"))
    gen = RecordingGenerator()

    row = await _generate(db_session, loc, gen, require_topic=True)

    assert (row.topic_kind, row.topic_key, row.topic_label) == ("OWNER_SERVICE", "owner:hair coloring", "Hair Coloring")
    [inp] = gen.inputs
    assert inp.topic == "Hair Coloring"
    assert inp.services == [BusinessService(name="Hair Coloring", description="Root touch-ups and full colour")]
    assert inp.google_category == "Beauty Parlour"  # category stays context


async def test_selected_first_and_the_combined_list_is_capped_at_25(db_session):
    google = [{"kind": "free_form", "category": "c", "display_name": f"Google {i:02d}"} for i in range(20)]
    loc = await _skyra(db_session, service_items=google)
    await _add_owner(db_session, loc, *[(f"Owner {i:02d}", None) for i in range(10)])
    gen = RecordingGenerator()

    await _generate(db_session, loc, gen, topic=None)

    [inp] = gen.inputs
    assert len(inp.services) == 25  # never 20 Google + 10 owner
    assert inp.services[0].name == inp.topic


async def test_inactive_owner_services_are_excluded_immediately(db_session):
    loc = await _skyra(db_session, service_items=[])
    await _add_owner(db_session, loc, ("Facial", None), active=False)
    gen = RecordingGenerator()
    with pytest.raises(GenerationBlockedError):
        await _generate(db_session, loc, gen, require_topic=True)
    assert gen.calls == 0


async def test_manual_topic_wins_and_owner_services_stay_grounding_context(db_session):
    loc = await _skyra(db_session, service_items=[])
    await _add_owner(db_session, loc, ("Hair Coloring", None))
    gen = RecordingGenerator()

    row = await _generate(db_session, loc, gen, topic="Wedding season prep", require_topic=True)

    assert (row.topic_kind, row.topic_label) == ("MANUAL", "Wedding season prep")
    assert gen.inputs[0].services == [BusinessService(name="Hair Coloring")]


# ======================================================================
# 11F NO-TOPIC
# ======================================================================
async def test_no_google_and_no_owner_services_still_blocks_without_a_row(db_session):
    loc = await _skyra(db_session, service_items=[])
    gen = RecordingGenerator()
    with pytest.raises(GenerationBlockedError) as exc:
        await _generate(db_session, loc, gen, require_topic=True)
    assert exc.value.block_reason.value == "NO_TOPIC_AVAILABLE"
    assert "add services in sendlo" in str(exc.value).lower()
    assert gen.calls == 0
    rows = await db_session.scalars(select(GmbPostGenerationAttempt).where(
        GmbPostGenerationAttempt.gmb_location_id == loc.location_id))
    assert list(rows) == []


async def test_owner_services_alone_avoid_the_block(db_session):
    loc = await _skyra(db_session, service_items=[])
    await _add_owner(db_session, loc, ("Facial", None))
    gen = RecordingGenerator()
    row = await _generate(db_session, loc, gen, require_topic=True)
    assert row.topic_label == "Facial" and gen.calls == 1


async def test_manual_topic_with_no_services_is_never_blocked(db_session):
    loc = await _skyra(db_session, service_items=[])
    gen = RecordingGenerator()
    row = await _generate(db_session, loc, gen, topic="Hair Color", require_topic=True)
    assert row.topic_kind == "MANUAL" and gen.calls == 1


# ======================================================================
# QUERY COUNT
# ======================================================================
async def test_one_owner_service_query_and_one_rotation_history_query(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    await _add_owner(db_session, loc, ("hair coloring", None), ("Facial", None), ("Manicure", None))
    statements: list[tuple[str, object]] = []

    def _capture(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
        statements.append((statement, parameters))

    engine = db_session.sync_session.get_bind().engine
    event.listen(engine, "before_cursor_execute", _capture)
    try:
        gen = RecordingGenerator()
        await _generate(db_session, loc, gen)
    finally:
        event.remove(engine, "before_cursor_execute", _capture)

    owner_queries = [s for s, _ in statements if "FROM gmb.gmb_owner_services" in s]
    rotation_queries = [(s, p) for s, p in statements if "DISTINCT ON" in s and "topic_key" in s]
    assert len(owner_queries) == 1
    assert len(rotation_queries) == 1
    params = rotation_queries[0][1]
    keys = [v for v in (params.values() if isinstance(params, dict) else params) if isinstance(v, str)]
    assert "owner:hair coloring" in keys and "owner:facial" in keys  # one query covers Google + owner + aliases
    assert gen.calls == 1


# ======================================================================
# GROUNDING (validator) — owner services ground, history never does
# ======================================================================
def _input(**overrides) -> GMBPostGenerationInput:
    defaults = dict(
        post_type=GmbPostType.UPDATE, business_name="Skyra Unisex Salon", category=None, description=None,
        brand_tone=None, brand_instructions=None, topic="Hair Coloring", google_category="Beauty Parlour",
        max_chars=1500,
    )
    defaults.update(overrides)
    return GMBPostGenerationInput(**defaults)


def _check(body: str, **kw):
    return validate_post_output({"title": None, "body": body, "cta_text": None}, _input(**kw))


def test_owner_service_grounds_its_own_claim_but_not_a_specific_technique():
    services = [BusinessService(name="Hair Coloring")]
    assert _check(_RICH, services=services) == (True, None)
    balayage = _RICH.replace("offers hair coloring", "offers hair coloring and balayage")
    assert _check(balayage, services=services) == (False, "unsupported_service")


def test_owner_service_description_grounds_its_facts():
    services = [BusinessService(name="Hair Coloring", description="Root touch-ups and balayage")]
    balayage = _RICH.replace("offers hair coloring", "offers hair coloring and balayage")
    assert _check(balayage, services=services) == (True, None)


def test_history_still_never_grounds_with_owner_services_present():
    services = [BusinessService(name="Hair Coloring")]
    history = [RecentPost(post_type="UPDATE", title=None, body="Skyra Unisex Salon offers balayage. Enjoy 20% off!",
                          cta_text=None, topic_kind="OWNER_SERVICE", topic_label="Hair Coloring")]
    balayage = _RICH.replace("offers hair coloring", "offers hair coloring and balayage")
    assert _check(balayage, services=services, recent_posts=history) == (False, "unsupported_service")
    assert _check(_SPARSE + " Enjoy 20% off every colour.", services=services, recent_posts=history) == (
        False, "unsupported_offer",
    )


# ======================================================================
# SERIES (real committed Postgres)
# ======================================================================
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


async def test_auto_series_rotates_through_owner_services_with_history(created):
    async with database.session_scope() as session:
        loc = await seed_location(session, service_items=None)  # no Google services at all
        await session.execute(update(GmbLocation).where(GmbLocation.id == loc.location_id)
                              .values(primary_category_name="Beauty Parlour"))
        await GmbOwnerServiceRepository(session).create_many(
            gmb_location_id=loc.location_id, items=[("Hair Coloring", None), ("Facial", "Gentle cleanse")],
        )
        series = await insert_series(session, loc, start_date=TODAY + timedelta(days=1))
        occs = [await insert_occurrence(session, series, TODAY + timedelta(days=1 + i)) for i in range(2)]
    created.append(loc)
    settings = series_settings(gmb_post_series_min_generation_lead_seconds=60, gmb_post_series_horizon_days=0)
    gen = _RecordingDistinct()

    for _ in occs:  # per-location cap: one occurrence per pass
        await post_series_worker.run_once(settings=settings, generator=gen)

    assert gen.calls == 2  # one AI call per occurrence
    assert {i.topic for i in gen.inputs} == {"Hair Coloring", "Facial"}  # rotated, not repeated
    assert gen.inputs[0].recent_posts == [] and len(gen.inputs[1].recent_posts) == 1  # history still works
    async with database.session_scope() as session:
        rows = list(await session.scalars(select(GmbPostGenerationAttempt).where(
            GmbPostGenerationAttempt.gmb_location_id == loc.location_id)))
    assert {r.topic_kind for r in rows} == {"OWNER_SERVICE"}
    assert {r.topic_key for r in rows} == {"owner:hair coloring", "owner:facial"}

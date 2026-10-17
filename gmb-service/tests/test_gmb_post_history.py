"""GMB-11D: recent post history for content rotation.

Pins the contract: each generation reads this location's 5 most recent posts
(ONE bounded query, newest first, database order) and passes them to the model
as clearly-labelled HISTORY — to vary angle/opening/title/CTA — never as facts,
never changing which topic/service is selected. Fake generators only.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import event, select, update

from app.db.session import database
from app.core.redis import redis_client
from app.models.enums import GmbPostGenerationStatus, GmbPostType
from app.models.gmb_location import GmbLocation
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.repositories.gmb_post_generation_attempt_repository import GmbPostGenerationAttemptRepository
from app.services.ai.post_input import BusinessService, GMBPostGenerationInput, RecentPost
from app.services.ai.post_prompts import build_post_messages
from app.services.ai.post_validation import validate_post_output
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
from tests.test_gmb_post_topic_source import (
    _CATEGORY,
    _HAIR_COLORING,
    _KERATIN,
    RecordingGenerator,
    _generate,
    _skyra,
)

pytestmark = pytest.mark.asyncio

_BASE = datetime(2026, 9, 1, 9, 0, tzinfo=timezone.utc)


async def _post(db, loc, *, minutes: int, **kw) -> GmbPostGenerationAttempt:
    """A history row with an explicit database timestamp (rows inserted inside one
    test transaction would otherwise all share `now()`)."""
    defaults = dict(
        gmb_location_id=loc.location_id, post_type=GmbPostType.UPDATE, status=GmbPostGenerationStatus.SUCCEEDED,
        workflow_status="GENERATED", title=f"Title {minutes}", body=f"Body number {minutes} about hair care.",
        cta_text=f"CTA {minutes}", provider="OPENAI", model="gpt-4o-mini",
        topic_kind="GOOGLE_SERVICE_FREE_FORM", topic_label="Hair coloring",
        created_at=_BASE + timedelta(minutes=minutes),
    )
    defaults.update(kw)
    row = GmbPostGenerationAttempt(**defaults)
    db.add(row)
    await db.flush()
    return row


async def _history_for(db_session, loc, **kw) -> list[RecentPost]:
    gen = RecordingGenerator()
    await _generate(db_session, loc, gen, **kw)
    return gen.inputs[0].recent_posts


# ======================================================================
# HISTORY INPUT
# ======================================================================
async def test_no_history_is_an_empty_list(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    assert await _history_for(db_session, loc) == []


async def test_one_previous_post_is_included_with_its_current_content(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    await _post(db_session, loc, minutes=1)

    [item] = await _history_for(db_session, loc)

    assert item == RecentPost(
        post_type="UPDATE", title="Title 1", body="Body number 1 about hair care.", cta_text="CTA 1",
        topic_kind="GOOGLE_SERVICE_FREE_FORM", topic_label="Hair coloring",
    )


async def test_five_posts_are_included_newest_first(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    for m in range(1, 6):
        await _post(db_session, loc, minutes=m)

    history = await _history_for(db_session, loc)

    assert [h.title for h in history] == ["Title 5", "Title 4", "Title 3", "Title 2", "Title 1"]


async def test_more_than_five_keeps_only_the_newest_five(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    for m in range(1, 9):
        await _post(db_session, loc, minutes=m)

    history = await _history_for(db_session, loc)

    assert [h.title for h in history] == ["Title 8", "Title 7", "Title 6", "Title 5", "Title 4"]


async def test_other_locations_never_leak_into_history(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    other = await seed_location(db_session)
    await _post(db_session, other, minutes=5, title="Someone else's post")
    await _post(db_session, loc, minutes=1)

    assert [h.title for h in await _history_for(db_session, loc)] == ["Title 1"]


async def test_failed_template_and_abandoned_series_drafts_are_excluded(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    series = await insert_series(db_session, loc)
    skipped = await insert_occurrence(db_session, series, date(2026, 10, 1), status="SKIPPED")
    cancelled = await insert_occurrence(db_session, series, date(2026, 10, 2), status="CANCELLED")
    expired = await insert_occurrence(db_session, series, date(2026, 10, 3), status="EXPIRED")
    published_slot = await insert_occurrence(db_session, series, date(2026, 10, 4), status="CANCELLED")
    live_slot = await insert_occurrence(db_session, series, date(2026, 10, 5), status="AWAITING_APPROVAL")

    await _post(db_session, loc, minutes=1, title="kept: interactive draft")
    await _post(db_session, loc, minutes=2, title="dropped: failed", status=GmbPostGenerationStatus.FAILED,
                workflow_status=None, body=None)
    await _post(db_session, loc, minutes=3, title="dropped: template stub", provider="template")
    await _post(db_session, loc, minutes=4, title="dropped: skipped slot", series_occurrence_id=skipped.id)
    await _post(db_session, loc, minutes=5, title="dropped: cancelled slot", series_occurrence_id=cancelled.id,
                workflow_status="EDITED", edited_body="edited but never approved", edited_title="dropped")
    await _post(db_session, loc, minutes=6, title="dropped: expired slot", series_occurrence_id=expired.id)
    await _post(db_session, loc, minutes=7, title="kept: published although slot cancelled",
                series_occurrence_id=published_slot.id, workflow_status="PUBLISHED")
    await _post(db_session, loc, minutes=8, title="kept: awaiting approval", series_occurrence_id=live_slot.id)

    titles = [h.title for h in await _history_for(db_session, loc)]

    assert titles == [
        "kept: awaiting approval", "kept: published although slot cancelled", "kept: interactive draft",
    ]


async def test_discarded_posts_are_excluded_and_restored_ones_return(db_session):
    """POST-MGMT-2: a discarded post never reaches the model's recent-history block — including a
    discarded series draft (discard skips its slot, but DISCARDED is not GENERATED/EDITED, so the
    abandoned-draft rule alone would have let it back in). Published history is untouched."""
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    series = await insert_series(db_session, loc)
    skipped = await insert_occurrence(db_session, series, date(2026, 10, 1), status="SKIPPED")

    await _post(db_session, loc, minutes=1, title="kept: published", workflow_status="PUBLISHED")
    await _post(db_session, loc, minutes=2, title="dropped: discarded draft", workflow_status="DISCARDED")
    await _post(db_session, loc, minutes=3, title="dropped: discarded series draft", workflow_status="DISCARDED",
                series_occurrence_id=skipped.id)
    restored = await _post(db_session, loc, minutes=4, title="dropped then restored", workflow_status="DISCARDED")

    assert [h.title for h in await _history_for(db_session, loc)] == ["kept: published"]

    restored.workflow_status = "GENERATED"  # what restore does
    await db_session.flush()
    titles = [h.title for h in await _history_for(db_session, loc)]  # (+ the post the first call generated)
    assert "dropped then restored" in titles and "kept: published" in titles
    assert not {"dropped: discarded draft", "dropped: discarded series draft"} & set(titles)


async def test_topic_rotation_still_counts_a_discarded_post_as_a_use(db_session):
    """Rotation recency is unchanged by POST-MGMT-2: a discarded post still marks its service as
    recently used (as an abandoned draft does), so the rejected service is not re-proposed first."""
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    row = await _post(db_session, loc, minutes=9, workflow_status="DISCARDED", topic_key="svc:hair-coloring")
    used = await GmbPostGenerationAttemptRepository(db_session).get_last_used_at_for_topic_keys(
        gmb_location_id=loc.location_id, topic_keys=["svc:hair-coloring"]
    )
    assert used == {"svc:hair-coloring": row.created_at}


async def test_owner_edited_content_replaces_the_generated_content(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    await _post(db_session, loc, minutes=1, workflow_status="APPROVED",
                edited_title="Owner title", edited_body="Owner's own words.", edited_cta_text="Owner CTA")

    [item] = await _history_for(db_session, loc)

    assert (item.title, item.body, item.cta_text) == ("Owner title", "Owner's own words.", "Owner CTA")


async def test_timestamp_ties_are_broken_deterministically_by_id(db_session):
    loc = await _skyra(db_session, service_items=[])
    a = await _post(db_session, loc, minutes=1, title="A")
    b = await _post(db_session, loc, minutes=1, title="B")

    rows = await GmbPostGenerationAttemptRepository(db_session).list_recent_content(
        gmb_location_id=loc.location_id, limit=5, body_chars=100,
    )

    expected = [p.title for p in sorted((a, b), key=lambda r: r.id, reverse=True)]
    assert [r[1] for r in rows] == expected


async def test_long_bodies_are_truncated_deterministically_at_a_word_boundary(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    await _post(db_session, loc, minutes=1, body=("colour care matters " * 60).strip())

    [item] = await _history_for(db_session, loc)

    assert len(item.body) <= 701 and item.body.endswith("…")
    assert item.body[:-1] == item.body[:-1].rstrip() and not item.body[:-1].endswith("colou")


# ======================================================================
# PROMPT
# ======================================================================
def _input(**overrides) -> GMBPostGenerationInput:
    defaults = dict(
        post_type=GmbPostType.UPDATE, business_name="Skyra Unisex Salon", category=None, description=None,
        brand_tone=None, brand_instructions=None, topic="Hair coloring", google_category=_CATEGORY,
        services=[BusinessService(name="Hair coloring")], max_chars=1500,
    )
    defaults.update(overrides)
    return GMBPostGenerationInput(**defaults)


_HISTORY = [
    RecentPost(post_type="UPDATE", title=f"Hair color angle {i}", body=f"Opening sentence {i}. Develops angle {i}.",
               cta_text=f"Book angle {i}", topic_kind="GOOGLE_SERVICE_FREE_FORM", topic_label="Hair coloring")
    for i in range(5)
]


def _recent_block(user: str) -> list:
    start = user.index("[", user.index("RECENT POSTS"))
    obj, _ = json.JSONDecoder().raw_decode(user, start)
    return obj


def test_history_appears_in_its_own_bounded_section_between_this_post_and_style():
    _, user = build_post_messages(_input(recent_posts=_HISTORY))
    assert user.index("THIS POST") < user.index("RECENT POSTS") < user.index("STYLE GUIDANCE")
    block = _recent_block(user)
    assert len(block) == 5
    assert block[0] == {
        "post_type": "UPDATE", "topic": "Hair coloring", "title": "Hair color angle 0",
        "body": "Opening sentence 0. Develops angle 0.", "call_to_action": "Book angle 0",
    }


def test_no_history_means_no_section():
    _, user = build_post_messages(_input())
    assert "RECENT POSTS" not in user


def test_prompt_forbids_repetition_and_marks_history_as_not_facts():
    system, user = build_post_messages(_input(recent_posts=_HISTORY))
    lowered = system.lower()
    for phrase in ("hook", "opening", "angle", "title pattern", "call-to-action wording",
                   "sentence structure", "service list", "benefit framing", "never paraphrase"):
        assert phrase in lowered
    assert "recent posts are history, not facts" in lowered
    assert "history only, never a source of fact" in user.lower()
    assert "cover a different aspect of it" in lowered


def test_topic_stays_authoritative_and_services_stay_grounded_facts_with_history():
    system, user = build_post_messages(_input(recent_posts=_HISTORY))
    assert "recent posts never changes the subject" in system.lower()
    start = user.index("{", user.index("THIS POST"))
    assert json.JSONDecoder().raw_decode(user, start)[0]["topic"] == "Hair coloring"
    start = user.index("{", user.index("BUSINESS CONTEXT"))
    assert json.JSONDecoder().raw_decode(user, start)[0]["business_services"] == [{"name": "Hair coloring"}]


# ======================================================================
# FACTUALITY — history is never grounding
# ======================================================================
def test_an_unsupported_technique_in_history_does_not_authorize_it_now():
    history = [RecentPost(post_type="UPDATE", title="Balayage at Skyra", body="Skyra Unisex Salon offers balayage.",
                          cta_text=None, topic_kind="MANUAL", topic_label="Balayage")]
    body = _RICH.replace("offers hair coloring", "offers hair coloring and balayage")
    inp = _input(recent_posts=history)
    assert validate_post_output({"title": None, "body": body, "cta_text": None}, inp) == (False, "unsupported_service")


def test_an_unsupported_claim_from_history_is_not_grounded_now():
    history = [RecentPost(post_type="UPDATE", title=None, body="Enjoy a 20% discount on every color!", cta_text=None,
                          topic_kind=None, topic_label=None)]
    body = _SPARSE + " Enjoy a 20% discount on every color."
    inp = _input(topic="Hair Color", recent_posts=history)
    assert validate_post_output({"title": None, "body": body, "cta_text": None}, inp) == (False, "unsupported_offer")


def test_a_supported_current_service_remains_allowed_with_history_present():
    inp = _input(recent_posts=_HISTORY)
    assert validate_post_output({"title": None, "body": _RICH, "cta_text": None}, inp) == (True, None)


# ======================================================================
# REPETITION / PROVENANCE / NO REUSE
# ======================================================================
async def test_successive_generations_see_growing_history_and_distinct_input_hashes(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    gen = RecordingGenerator()

    first = await _generate(db_session, loc, gen)
    await db_session.execute(update(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.id == first.id)
                             .values(created_at=_BASE))  # make ordering explicit inside one test transaction
    second = await _generate(db_session, loc, gen)

    assert gen.calls == 2  # every generation reaches the provider — nothing reused/cached
    assert gen.inputs[0].recent_posts == []
    assert [p.body for p in gen.inputs[1].recent_posts] == ["Post 1"]
    assert first.topic_label == second.topic_label == "Hair coloring"  # same topic...
    assert first.input_hash != second.input_hash  # ...different history -> different input
    assert (first.input_snapshot["recent_posts_count"], second.input_snapshot["recent_posts_count"]) == (0, 1)
    assert build_post_messages(gen.inputs[0])[1] != build_post_messages(gen.inputs[1])[1]


# ======================================================================
# PERFORMANCE — one bounded history query per generation
# ======================================================================
async def test_exactly_one_bounded_history_query_per_generation(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING, _KERATIN])
    for m in range(1, 9):
        await _post(db_session, loc, minutes=m)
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

    history = [(s, p) for s, p in statements if "gmb_post_series_occurrences" in s and "LIMIT" in s.upper()]
    assert len(history) == 1  # one query — never one per history item
    sql, params = history[0]
    assert "gmb_location_id" in sql and "ORDER BY" in sql.upper()
    assert 5 in (params.values() if isinstance(params, dict) else params)  # bounded by LIMIT 5
    assert len(gen.inputs[0].recent_posts) == 5


# ======================================================================
# PRODUCTION-LIKE SKYRA SCENARIO
# ======================================================================
async def test_skyra_hair_coloring_with_five_recent_angles(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    angles = ["choosing a shade", "maintenance", "preparation", "aftercare", "refreshing a colour"]
    for i, angle in enumerate(angles, start=1):
        await _post(db_session, loc, minutes=i, title=f"Hair coloring: {angle}", body=f"A post about {angle}.")
    gen = RecordingGenerator()

    await _generate(db_session, loc, gen)

    [inp] = gen.inputs
    assert inp.google_category == _CATEGORY
    assert inp.topic == "Hair coloring"
    assert inp.services == [BusinessService(name="Hair coloring")]
    assert [p.title for p in inp.recent_posts] == [f"Hair coloring: {a}" for a in reversed(angles)]
    system, user = build_post_messages(inp)
    assert "choose a fresh customer-focused angle" in system.lower()
    assert all(f"Hair coloring: {a}" in user for a in angles)


# ======================================================================
# SERIES — each occurrence sees the drafts generated before it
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


def _settings():
    return series_settings(gmb_post_series_min_generation_lead_seconds=60, gmb_post_series_horizon_days=0)


async def test_series_occurrences_each_see_the_previous_occurrences(created):
    async with database.session_scope() as session:
        loc = await seed_location(session)  # two services by default (GMB-11C)
        await session.execute(update(GmbLocation).where(GmbLocation.id == loc.location_id)
                              .values(primary_category_name=_CATEGORY))
        await session.flush()
        prior = GmbPostGenerationAttempt(
            gmb_location_id=loc.location_id, post_type=GmbPostType.UPDATE, status=GmbPostGenerationStatus.SUCCEEDED,
            workflow_status="PUBLISHED", title="Prior post", body="An earlier published post.", provider="OPENAI",
        )
        session.add(prior)
        series = await insert_series(session, loc, start_date=TODAY + timedelta(days=1))
        occs = [await insert_occurrence(session, series, TODAY + timedelta(days=1 + i)) for i in range(3)]
    created.append(loc)
    gen = _RecordingDistinct()

    for _ in occs:  # per-location cap: one occurrence per pass, each committed before the next
        await post_series_worker.run_once(settings=_settings(), generator=gen)

    assert gen.calls == 3  # one AI call per occurrence — never per history item
    bodies = [[p.body for p in i.recent_posts] for i in gen.inputs]
    assert bodies[0] == ["An earlier published post."]
    assert bodies[1][0].endswith("(occurrence 1)") and bodies[1][1:] == ["An earlier published post."]
    assert [b.split("(occurrence ")[-1] for b in bodies[2][:2]] == ["2)", "1)"]
    assert bodies[2][2] == "An earlier published post."
    # service LRU is unchanged by history: the two services rotate
    topics = [i.topic for i in gen.inputs]
    assert topics[0] != topics[1] and topics[2] == topics[0]


async def test_manual_series_topic_is_unchanged_by_history(created):
    async with database.session_scope() as session:
        loc = await seed_location(session, service_items=None)
        session.add(GmbPostGenerationAttempt(
            gmb_location_id=loc.location_id, post_type=GmbPostType.UPDATE, status=GmbPostGenerationStatus.SUCCEEDED,
            workflow_status="GENERATED", title="Old", body="Old post about nails.", provider="OPENAI",
            topic_kind="MANUAL", topic_label="Nail art",
        ))
        series = await insert_series(session, loc, start_date=TODAY + timedelta(days=1), topic_mode="MANUAL",
                                     topic="Hair Color")
        await insert_occurrence(session, series, TODAY + timedelta(days=1))
    created.append(loc)
    gen = _RecordingDistinct()

    await post_series_worker.run_once(settings=_settings(), generator=gen)

    [inp] = gen.inputs
    assert inp.topic == "Hair Color"
    assert [p.topic_label for p in inp.recent_posts] == ["Nail art"]


async def test_no_service_auto_series_still_refuses_before_reading_history(created):
    async with database.session_scope() as session:
        loc = await seed_location(session, service_items=None)
        series = await insert_series(session, loc, start_date=TODAY + timedelta(days=1))
        await insert_occurrence(session, series, TODAY + timedelta(days=1))
    created.append(loc)
    gen = _RecordingDistinct()

    await post_series_worker.run_once(settings=_settings(), generator=gen)

    assert gen.calls == 0
    async with database.session_scope() as session:
        rows = list(await session.scalars(
            select(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.gmb_location_id == loc.location_id)
        ))
    assert rows == []

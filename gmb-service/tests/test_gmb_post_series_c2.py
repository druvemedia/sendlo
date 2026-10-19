"""GMB-C2: series-occurrence correctness for clients.

  C2-1  the authoritative `generation_state` (+ the persisted bookkeeping it is
        derived from) on the occurrence response;
  C2-2  a post is matched to its slot by EITHER link — the slot's `post_id` or the
        draft's own `series_occurrence_id` (present from the moment the draft is
        committed) — and the post response carries `series_occurrence_id`;
  C2-3  the post's `series` reference carries the slot's state, time and the parent
        series' status, from the same single query;
  B1    a draft discarded while its series was paused never comes back as the slot's
        post on resume, and a discarded not-yet-linked draft gives up its slot.

The pure `generation_state` tests need no database; the rest run against the real
migrated schema through the rollback `db_session` fixture.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.v1.posts import _series_ref
from app.core.config import get_settings
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_series import GmbPostSeriesOccurrence
from app.repositories.gmb_post_series_repository import GmbPostSeriesRepository
from app.schemas.post import GmbPostResponse
from app.schemas.post_series import GmbPostSeriesOccurrenceResponse
from app.services.series_generation_state import (
    QUEUED,
    RETRY_SCHEDULED,
    RUNNING,
    STALE,
    UNKNOWN,
    generation_state,
)
from tests.series_test_utils import graph, insert_occurrence, insert_series, seed_location

TODAY = date.today()
NOW = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)
TTL = 900


# =============================================================== C2-1 (pure)
def _state(status, claimed=None, retry=None, ttl=TTL, now=NOW):
    return generation_state(status=status, generation_claimed_at=claimed, next_generation_at=retry, claim_ttl_seconds=ttl, now=now)


def test_pending_generation_is_queued_or_retry_scheduled():
    assert _state("PENDING_GENERATION") == QUEUED
    assert _state("PENDING_GENERATION", retry=NOW + timedelta(minutes=30)) == RETRY_SCHEDULED
    # A retry time that has passed: claimable again.
    assert _state("PENDING_GENERATION", retry=NOW - timedelta(seconds=1)) == QUEUED
    assert _state("PENDING_GENERATION", retry=NOW) == QUEUED


def test_generating_is_running_within_the_claim_ttl_and_stale_strictly_after():
    assert _state("GENERATING", claimed=NOW - timedelta(seconds=10)) == RUNNING
    # The worker recovers claims STRICTLY older than the TTL: exactly TTL old is still running.
    assert _state("GENERATING", claimed=NOW - timedelta(seconds=TTL)) == RUNNING
    assert _state("GENERATING", claimed=NOW - timedelta(seconds=TTL + 1)) == STALE


def test_the_ttl_is_the_callers_not_a_constant():
    claimed = NOW - timedelta(seconds=400)
    assert _state("GENERATING", claimed=claimed, ttl=300) == STALE
    assert _state("GENERATING", claimed=claimed, ttl=600) == RUNNING


def test_inconsistent_metadata_is_unknown_and_other_statuses_have_no_state():
    assert _state("GENERATING", claimed=None) == UNKNOWN
    for status in ("AWAITING_APPROVAL", "SCHEDULED", "PUBLISHED", "GENERATION_FAILED", "EXPIRED", "SKIPPED", "CANCELLED", None, "NEW_STATUS"):
        assert _state(status, claimed=NOW, retry=NOW + timedelta(hours=1)) is None


def test_naive_timestamps_are_treated_as_utc():
    assert _state("GENERATING", claimed=(NOW - timedelta(seconds=TTL + 5)).replace(tzinfo=None)) == STALE
    assert _state("PENDING_GENERATION", retry=(NOW + timedelta(minutes=5)).replace(tzinfo=None)) == RETRY_SCHEDULED


# =============================================================== C2-1 (schema)
def _occ_row(**overrides):
    base = dict(
        id=uuid.uuid4(), series_id=uuid.uuid4(), occurrence_date=TODAY, scheduled_local=f"{TODAY.isoformat()}T09:00",
        scheduled_for=datetime.now(timezone.utc) + timedelta(days=1), time_zone="UTC", dst_adjusted=False,
        status="GENERATING", post_id=None, schedule_id=None, failure_reason=None, failure_message=None,
        generation_block_reason=None, created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc),
        generation_attempts=1, generation_claimed_at=datetime.now(timezone.utc), next_generation_at=None,
        generation_lock_token=uuid.uuid4(),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_occurrence_response_carries_the_bookkeeping_and_the_server_state_never_the_token():
    data = GmbPostSeriesOccurrenceResponse.model_validate(_occ_row()).model_dump(mode="json")
    assert data["generation_attempts"] == 1
    assert data["generation_claimed_at"] is not None and data["next_generation_at"] is None
    assert data["generation_state"] == RUNNING
    assert data["generation_max_attempts"] == get_settings().gmb_post_series_generation_max_attempts
    assert "generation_lock_token" not in data


def test_occurrence_response_uses_the_deployments_claim_ttl():
    ttl = get_settings().gmb_post_series_claim_ttl_seconds
    old = datetime.now(timezone.utc) - timedelta(seconds=ttl + 60)
    assert GmbPostSeriesOccurrenceResponse.model_validate(_occ_row(generation_claimed_at=old)).generation_state == STALE
    retry = _occ_row(status="PENDING_GENERATION", generation_claimed_at=None, generation_attempts=1,
                     next_generation_at=datetime.now(timezone.utc) + timedelta(minutes=30), failure_reason="GENERATION_RETRY")
    assert GmbPostSeriesOccurrenceResponse.model_validate(retry).generation_state == RETRY_SCHEDULED
    assert GmbPostSeriesOccurrenceResponse.model_validate(_occ_row(status="AWAITING_APPROVAL")).generation_state is None


# =============================================================== C2-2 / C2-3 (database)
pytestmark_db = pytest.mark.asyncio


def _draft(loc, occ_id, *, workflow_status="GENERATED", status="SUCCEEDED") -> GmbPostGenerationAttempt:
    return GmbPostGenerationAttempt(
        id=uuid.uuid4(), gmb_location_id=loc.location_id, post_type="UPDATE", status=status,
        body="A series draft.", workflow_status=workflow_status, series_occurrence_id=occ_id,
    )


async def _reload(session, occ_id):
    return await session.scalar(
        select(GmbPostSeriesOccurrence).where(GmbPostSeriesOccurrence.id == occ_id).execution_options(populate_existing=True)
    )


@pytestmark_db
async def test_a_draft_written_but_not_yet_linked_is_matched_through_series_occurrence_id(db_session):
    loc = await seed_location(db_session)
    series = await insert_series(db_session, loc, start_date=TODAY)
    occ = await insert_occurrence(db_session, series, TODAY + timedelta(days=2), status="GENERATING",
                                  generation_lock_token=uuid.uuid4(), generation_claimed_at=datetime.now(timezone.utc))
    draft = _draft(loc, occ.id)
    db_session.add(draft)
    await db_session.flush()
    assert occ.post_id is None  # the worker hasn't linked it yet

    refs = await GmbPostSeriesRepository(db_session).occurrence_refs_for_posts([draft.id])
    assert set(refs) == {draft.id}
    found, series_status = refs[draft.id]
    assert found.id == occ.id and series_status == "ACTIVE"

    ref = _series_ref(refs[draft.id])
    assert ref.occurrence_id == occ.id and ref.status == "GENERATING" and ref.series_status == "ACTIVE"
    assert ref.scheduled_local == occ.scheduled_local and ref.time_zone == occ.time_zone and ref.scheduled_for == occ.scheduled_for
    # The post response carries the stable identity itself (refresh: server defaults loaded, no lazy IO).
    await db_session.refresh(draft)
    assert GmbPostResponse.model_validate(draft).series_occurrence_id == occ.id


@pytestmark_db
async def test_an_already_linked_draft_and_an_ordinary_post(db_session):
    loc = await seed_location(db_session)
    series = await insert_series(db_session, loc, start_date=TODAY)
    occ = await insert_occurrence(db_session, series, TODAY + timedelta(days=3), status="AWAITING_APPROVAL")
    linked = _draft(loc, occ.id)
    ordinary = _draft(loc, None)
    db_session.add_all([linked, ordinary])
    await db_session.flush()
    occ.post_id = linked.id
    await db_session.flush()

    refs = await GmbPostSeriesRepository(db_session).occurrence_refs_for_posts([linked.id, ordinary.id])
    assert set(refs) == {linked.id}  # one entry, not two, for a post matched by both links
    assert refs[linked.id][0].id == occ.id
    assert (await GmbPostSeriesRepository(db_session).occurrences_for_posts([linked.id]))[linked.id].id == occ.id
    await db_session.refresh(ordinary)
    assert GmbPostResponse.model_validate(ordinary).series_occurrence_id is None


@pytestmark_db
async def test_ended_slot_states_are_on_the_reference(db_session):
    loc = await seed_location(db_session)
    series = await insert_series(db_session, loc, start_date=TODAY)
    cases = {
        "EXPIRED": dict(status="EXPIRED", failure_reason="NOT_APPROVED"),
        "SKIPPED": dict(status="SKIPPED", failure_reason="OWNER_SKIPPED"),
        "CANCELLED": dict(status="CANCELLED", failure_reason="SERIES_CANCELLED"),
        "PAUSED": dict(status="CANCELLED", failure_reason="SERIES_PAUSED"),
        "SCHEDULED": dict(status="SCHEDULED", failure_reason=None),
    }
    drafts = {}
    for i, (name, fields) in enumerate(cases.items()):
        occ = await insert_occurrence(db_session, series, TODAY + timedelta(days=4 + i), **fields)
        drafts[name] = _draft(loc, occ.id)
        db_session.add(drafts[name])
    await db_session.flush()
    refs = await GmbPostSeriesRepository(db_session).occurrence_refs_for_posts([d.id for d in drafts.values()])
    for name, fields in cases.items():
        ref = _series_ref(refs[drafts[name].id])
        assert (ref.status, ref.failure_reason) == (fields["status"], fields["failure_reason"]), name


@pytestmark_db
async def test_at_most_one_succeeded_draft_per_occurrence_is_still_enforced(db_session):
    loc = await seed_location(db_session)
    series = await insert_series(db_session, loc, start_date=TODAY)
    occ = await insert_occurrence(db_session, series, TODAY + timedelta(days=2), status="GENERATING")
    db_session.add(_draft(loc, occ.id))
    await db_session.flush()
    db_session.add(_draft(loc, occ.id))
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()


# =============================================================== B1 (database)
@pytestmark_db
async def test_resume_never_revives_a_paused_slot_whose_draft_was_discarded(db_session):
    loc = await seed_location(db_session)
    series = await insert_series(db_session, loc, start_date=TODAY)
    future = TODAY + timedelta(days=5)
    paused = dict(status="CANCELLED", failure_reason="SERIES_PAUSED")
    linked_discarded = await insert_occurrence(db_session, series, future, **paused)
    unlinked_discarded = await insert_occurrence(db_session, series, future + timedelta(days=1), **paused)
    kept = await insert_occurrence(db_session, series, future + timedelta(days=2), **paused)
    empty = await insert_occurrence(db_session, series, future + timedelta(days=3), **paused)

    d1 = _draft(loc, linked_discarded.id, workflow_status="DISCARDED")
    d2 = _draft(loc, unlinked_discarded.id, workflow_status="DISCARDED")  # never linked (post_id stays NULL)
    d3 = _draft(loc, kept.id)
    db_session.add_all([d1, d2, d3])
    await db_session.flush()
    linked_discarded.post_id = d1.id
    kept.post_id = d3.id
    await db_session.flush()

    revived = await GmbPostSeriesRepository(db_session).revive_paused(series.id, pattern_version=series.pattern_version, min_lead=timedelta(hours=2))
    assert revived == 2
    assert (await _reload(db_session, linked_discarded.id)).status == "CANCELLED"
    assert (await _reload(db_session, unlinked_discarded.id)).status == "CANCELLED"
    assert (await _reload(db_session, kept.id)).status == "AWAITING_APPROVAL"  # ordinary resume unchanged
    assert (await _reload(db_session, empty.id)).status == "PENDING_GENERATION"


@pytestmark_db
async def test_discarding_a_not_yet_linked_draft_skips_its_generating_slot(db_session):
    loc = await seed_location(db_session)
    series = await insert_series(db_session, loc, start_date=TODAY)
    occ = await insert_occurrence(db_session, series, TODAY + timedelta(days=2), status="GENERATING",
                                  generation_lock_token=uuid.uuid4(), generation_claimed_at=datetime.now(timezone.utc))
    draft = _draft(loc, occ.id, workflow_status="DISCARDED")
    db_session.add(draft)
    await db_session.flush()
    svc = await graph(db_session)
    await db_session.commit()

    await svc.on_post_discarded(user_id=loc.owner_id, post_id=draft.id)
    fresh = await _reload(db_session, occ.id)
    assert (fresh.status, fresh.failure_reason) == ("SKIPPED", "OWNER_SKIPPED")
    # The worker's link CAS can no longer attach the discarded draft (its token was cleared).
    assert fresh.post_id is None and fresh.generation_lock_token is None


@pytestmark_db
async def test_discarding_an_active_linked_draft_still_skips_and_an_ended_slot_is_left_alone(db_session):
    loc = await seed_location(db_session)
    series = await insert_series(db_session, loc, start_date=TODAY)
    active = await insert_occurrence(db_session, series, TODAY + timedelta(days=2), status="AWAITING_APPROVAL")
    ended = await insert_occurrence(db_session, series, TODAY + timedelta(days=3), status="EXPIRED", failure_reason="NOT_APPROVED")
    a, e = _draft(loc, active.id, workflow_status="DISCARDED"), _draft(loc, ended.id, workflow_status="DISCARDED")
    db_session.add_all([a, e])
    await db_session.flush()
    active.post_id, ended.post_id = a.id, e.id
    await db_session.flush()
    svc = await graph(db_session)
    await db_session.commit()

    await svc.on_post_discarded(user_id=loc.owner_id, post_id=a.id)
    await svc.on_post_discarded(user_id=loc.owner_id, post_id=e.id)
    assert (await _reload(db_session, active.id)).status == "SKIPPED"
    assert (await _reload(db_session, ended.id)).status == "EXPIRED"

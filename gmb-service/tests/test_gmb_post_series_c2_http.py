"""GMB-C2.1: the C2 contract over HTTP, against the real app + Postgres/Redis (Google is
the fake client; no AI provider is called — the series worker gets a fake generator).

  * `GET /gmb/posts/{id}` (and the list) serialize `series_occurrence_id` and the
    extended `series` reference (slot status, reason, time, parent series status);
  * `GET /gmb/post-series/{id}/occurrences` serializes `generation_state` and the
    nullable bookkeeping it is derived from — never the claim token;
  * the lost-link-CAS sequence: the series is paused WHILE the worker writes a draft,
    so the draft is committed with `series_occurrence_id` but the link CAS loses.
    Discard → resume keeps the slot cancelled (B1); restore BEFORE resume brings the
    slot back and the worker links that same draft (no second draft, no AI call).

Seeding and checks run on their OWN engine and event loop (`_db`), which is safe while
a `TestClient` (owning the app's engine) is open — the `test_gmb_post_discard` posture.
Every test removes what it committed (`cleanup`), so no ACTIVE series survives into a
later worker test.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.post_series import series_state_rate_limit
from app.api.v1.posts import post_discard_rate_limit
from app.core.config import get_settings
from app.main import app
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_series import GmbPostSeriesOccurrence
from tests.image_test_utils import make_store
from tests.series_test_utils import (
    DistinctTextGenerator,
    SeededLocation,
    cleanup,
    graph,
    insert_occurrence,
    insert_series,
    seed_location,
    series_settings,
)
from tests.test_gmb_post_publish_api import _auth_header
from tests.test_gmb_post_schedule_api import _env, fake_client  # noqa: F401 - fixtures

TODAY = date.today()


@pytest.fixture(autouse=True)
def _no_limits():
    for dep in (post_discard_rate_limit, series_state_rate_limit):
        app.dependency_overrides[dep] = lambda: None
    yield
    for dep in (post_discard_rate_limit, series_state_rate_limit):
        app.dependency_overrides.pop(dep, None)


def _db(fn):
    """Runs `fn(session, sessions)` on its own engine and loop and commits; `sessions`
    opens further, independent sessions (a concurrent actor)."""

    async def _impl():
        engine = create_async_engine(get_settings().database_url)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with sessions() as session:
                result = await fn(session, sessions)
                await session.commit()
                return result
        finally:
            await engine.dispose()

    return asyncio.run(_impl())


def _cleanup(loc: SeededLocation) -> None:
    async def fn(session, _sessions):
        await cleanup(session, loc)

    _db(fn)


def _occ(occ_id) -> tuple[str, str | None, uuid.UUID | None]:
    async def fn(session, _sessions):
        row = await session.scalar(select(GmbPostSeriesOccurrence).where(GmbPostSeriesOccurrence.id == occ_id))
        return row.status, row.failure_reason, row.post_id

    return _db(fn)


def _draft(loc: SeededLocation, occ_id, **fields) -> GmbPostGenerationAttempt:
    values = dict(
        id=uuid.uuid4(), gmb_location_id=loc.location_id, post_type="UPDATE", status="SUCCEEDED",
        body="A series draft written for its slot.", workflow_status="GENERATED", series_occurrence_id=occ_id,
    )
    values.update(fields)
    return GmbPostGenerationAttempt(**values)


def _get_post(client, owner, post_id) -> dict:
    resp = client.get(f"/api/v1/gmb/posts/{post_id}", headers=_auth_header(owner))
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


# ================================================================ GET /gmb/posts/{id}
def test_get_post_serializes_series_occurrence_id_and_the_extended_reference():
    async def seed(session, _sessions):
        loc = await seed_location(session)
        active = await insert_series(session, loc, start_date=TODAY)
        writing = await insert_occurrence(session, active, TODAY + timedelta(days=3), status="GENERATING",
                                          generation_lock_token=uuid.uuid4(), generation_claimed_at=datetime.now(timezone.utc),
                                          generation_attempts=1)
        paused = await insert_series(session, loc, start_date=TODAY, status="PAUSED", paused_reason="OWNER")
        cancelled = await insert_occurrence(session, paused, TODAY + timedelta(days=4), status="CANCELLED", failure_reason="SERIES_PAUSED")
        unlinked = _draft(loc, writing.id)  # written, not yet linked: matched only by series_occurrence_id
        linked = _draft(loc, cancelled.id)
        ordinary = _draft(loc, None, body="An ordinary post.")
        session.add_all([unlinked, linked, ordinary])
        await session.flush()
        cancelled.post_id = linked.id
        await session.flush()
        return loc, active, writing, paused, cancelled, unlinked.id, linked.id, ordinary.id

    loc, active, writing, paused, cancelled, unlinked, linked, ordinary = _db(seed)
    try:
        with TestClient(app) as client:
            got = _get_post(client, loc.owner_id, unlinked)
            assert got["series_occurrence_id"] == str(writing.id)
            ref = got["series"]
            assert set(ref) == {"series_id", "occurrence_id", "occurrence_date", "status", "failure_reason",
                                "scheduled_local", "scheduled_for", "time_zone", "series_status"}
            assert {k: ref[k] for k in ("series_id", "occurrence_id", "occurrence_date", "status", "failure_reason",
                                        "scheduled_local", "time_zone", "series_status")} == {
                "series_id": str(active.id), "occurrence_id": str(writing.id), "occurrence_date": str(writing.occurrence_date),
                "status": "GENERATING", "failure_reason": None, "scheduled_local": writing.scheduled_local,
                "time_zone": writing.time_zone, "series_status": "ACTIVE",
            }
            assert _iso(ref["scheduled_for"]) == writing.scheduled_for

            paused_ref = _get_post(client, loc.owner_id, linked)["series"]
            assert (paused_ref["occurrence_id"], paused_ref["status"], paused_ref["failure_reason"], paused_ref["series_status"]) == (
                str(cancelled.id), "CANCELLED", "SERIES_PAUSED", "PAUSED",
            )

            plain = _get_post(client, loc.owner_id, ordinary)
            assert plain["series_occurrence_id"] is None and plain["series"] is None

            # The list carries the same reference (one joined query per page).
            listed = client.get(f"/api/v1/gmb/locations/{loc.location_id}/posts?page_size=100", headers=_auth_header(loc.owner_id))
            assert listed.status_code == 200, listed.text
            by_id = {item["id"]: item for item in listed.json()["data"]}
            assert by_id[str(unlinked)]["series_occurrence_id"] == str(writing.id)
            assert by_id[str(unlinked)]["series"] == ref
            assert by_id[str(ordinary)]["series"] is None
            for leak in ("generation_lock_token", str(writing.generation_lock_token)):
                assert leak not in listed.text
    finally:
        _cleanup(loc)


# ================================================== GET /gmb/post-series/{id}/occurrences
def test_occurrences_endpoint_serializes_generation_state_and_its_nullable_fields():
    settings = get_settings()
    ttl, max_attempts = settings.gmb_post_series_claim_ttl_seconds, settings.gmb_post_series_generation_max_attempts
    now = datetime.now(timezone.utc)
    token = uuid.uuid4()

    async def seed(session, _sessions):
        loc = await seed_location(session)
        series = await insert_series(session, loc, start_date=TODAY)
        rows = {
            "queued": dict(status="PENDING_GENERATION"),
            "retry_scheduled": dict(status="PENDING_GENERATION", generation_attempts=1, failure_reason="GENERATION_RETRY",
                                    failure_message="Draft generation failed (TimeoutError)", next_generation_at=now + timedelta(minutes=30)),
            "retry_due": dict(status="PENDING_GENERATION", generation_attempts=1, failure_reason="GENERATION_RETRY",
                              next_generation_at=now - timedelta(minutes=1)),
            "running": dict(status="GENERATING", generation_attempts=2, generation_lock_token=token, generation_claimed_at=now),
            "stale": dict(status="GENERATING", generation_attempts=1, generation_lock_token=uuid.uuid4(),
                          generation_claimed_at=now - timedelta(seconds=ttl + 300)),
            "unknown": dict(status="GENERATING", generation_attempts=1, generation_lock_token=uuid.uuid4(), generation_claimed_at=None),
            "awaiting": dict(status="AWAITING_APPROVAL", generation_attempts=1, generation_claimed_at=now),
        }
        ids = {}
        for i, (name, fields) in enumerate(rows.items()):
            ids[name] = (await insert_occurrence(session, series, TODAY + timedelta(days=2 + i), **fields)).id
        return loc, series.id, ids

    loc, series_id, ids = _db(seed)
    try:
        with TestClient(app) as client:
            resp = client.get(f"/api/v1/gmb/post-series/{series_id}/occurrences?page_size=100", headers=_auth_header(loc.owner_id))
        assert resp.status_code == 200, resp.text
        items = {item["id"]: item for item in resp.json()["data"]}
        got = {name: items[str(occ_id)] for name, occ_id in ids.items()}

        expected_state = {"queued": "queued", "retry_scheduled": "retry_scheduled", "retry_due": "queued", "running": "running",
                          "stale": "stale", "unknown": "unknown", "awaiting": None}
        assert {name: item["generation_state"] for name, item in got.items()} == expected_state
        assert {name: item["generation_attempts"] for name, item in got.items()} == {
            "queued": 0, "retry_scheduled": 1, "retry_due": 1, "running": 2, "stale": 1, "unknown": 1, "awaiting": 1,
        }
        assert all(item["generation_max_attempts"] == max_attempts for item in got.values())
        # Nullable fields are present and null (never omitted) when not set.
        assert got["queued"]["generation_claimed_at"] is None and got["queued"]["next_generation_at"] is None
        assert got["unknown"]["generation_claimed_at"] is None
        assert got["running"]["next_generation_at"] is None
        assert _iso(got["running"]["generation_claimed_at"]) == now
        assert _iso(got["retry_scheduled"]["next_generation_at"]) == now + timedelta(minutes=30)
        assert got["retry_scheduled"]["failure_message"] == "Draft generation failed (TimeoutError)"
        for item in got.values():
            assert "generation_lock_token" not in item
        assert str(token) not in resp.text
    finally:
        _cleanup(loc)


# ======================================= lost link CAS → discard → resume (and restore)
class PausingGenerator(DistinctTextGenerator):
    """The owner pauses the series — in their OWN transaction, as a concurrent request
    would — while the worker is writing the draft. Generation then commits the draft
    (with `series_occurrence_id`), but the worker's link CAS loses: the slot is
    CANCELLED and its claim token cleared."""

    def __init__(self, sessions, owner_id, series_id):
        super().__init__()
        self._sessions, self._owner_id, self._series_id = sessions, owner_id, series_id

    async def generate(self, inputs):
        if self.calls == 0:
            async with self._sessions() as other:
                await (await graph(other)).pause(user_id=self._owner_id, series_id=self._series_id)
        return await super().generate(inputs)


@dataclass
class LostLink:
    loc: SeededLocation
    series_id: uuid.UUID
    occ_id: uuid.UUID
    post_id: uuid.UUID


def _lose_the_link() -> LostLink:
    async def fn(session, sessions):
        loc = await seed_location(session)
        series = await insert_series(session, loc, start_date=TODAY)
        occ = await insert_occurrence(session, series, TODAY + timedelta(days=3))
        await session.commit()
        generator = PausingGenerator(sessions, loc.owner_id, series.id)
        svc = await graph(session, generator=generator, store=make_store(series_settings())[0])
        assert await svc.run_generation(occ.id) == "discarded"  # the link CAS lost
        post_id = await session.scalar(
            select(GmbPostGenerationAttempt.id).where(GmbPostGenerationAttempt.series_occurrence_id == occ.id)
        )
        assert post_id is not None
        return LostLink(loc, series.id, occ.id, post_id)

    return _db(fn)


def _run_worker_generation(occ_id) -> tuple[str, int, int]:
    """One worker generation pass for the slot; returns (outcome, AI calls, SUCCEEDED drafts for the slot)."""

    async def fn(session, _sessions):
        generator = DistinctTextGenerator()
        svc = await graph(session, generator=generator, store=make_store(series_settings())[0])
        outcome = await svc.run_generation(occ_id)
        drafts = await session.scalar(
            select(func.count()).select_from(GmbPostGenerationAttempt).where(
                GmbPostGenerationAttempt.series_occurrence_id == occ_id, GmbPostGenerationAttempt.status == "SUCCEEDED",
            )
        )
        return outcome, generator.calls, int(drafts or 0)

    return _db(fn)


def test_lost_link_then_discard_then_resume_keeps_the_slot_cancelled():
    s = _lose_the_link()
    owner = s.loc.owner_id
    try:
        assert _occ(s.occ_id) == ("CANCELLED", "SERIES_PAUSED", None)  # never linked
        with TestClient(app) as client:
            before = _get_post(client, owner, s.post_id)
            assert before["workflow_status"] == "GENERATED"
            assert before["series_occurrence_id"] == str(s.occ_id)
            assert (before["series"]["occurrence_id"], before["series"]["status"], before["series"]["failure_reason"],
                    before["series"]["series_status"]) == (str(s.occ_id), "CANCELLED", "SERIES_PAUSED", "PAUSED")

            discarded = client.post(f"/api/v1/gmb/posts/{s.post_id}/discard", headers=_auth_header(owner))
            assert discarded.status_code == 200, discarded.text
            assert discarded.json()["data"]["workflow_status"] == "DISCARDED"
            assert _occ(s.occ_id) == ("CANCELLED", "SERIES_PAUSED", None)  # an ended slot is left alone

            resumed = client.post(f"/api/v1/gmb/post-series/{s.series_id}/resume", headers=_auth_header(owner))
            assert resumed.status_code == 200, resumed.text
            assert resumed.json()["data"]["status"] == "ACTIVE"
            # B1: not revived for a discarded draft (found through series_occurrence_id alone).
            assert _occ(s.occ_id) == ("CANCELLED", "SERIES_PAUSED", None)

            after = _get_post(client, owner, s.post_id)
            assert (after["workflow_status"], after["series"]["status"], after["series"]["series_status"]) == (
                "DISCARDED", "CANCELLED", "ACTIVE",
            )
            occs = client.get(f"/api/v1/gmb/post-series/{s.series_id}/occurrences", headers=_auth_header(owner)).json()["data"]
            slot = next(o for o in occs if o["id"] == str(s.occ_id))
            assert (slot["status"], slot["post_id"], slot["generation_state"]) == ("CANCELLED", None, None)
        # The worker has nothing to do for it.
        assert _run_worker_generation(s.occ_id)[0] == "claim_lost"
    finally:
        _cleanup(s.loc)


def test_restored_before_resume_the_slot_comes_back_with_that_same_draft():
    s = _lose_the_link()
    owner = s.loc.owner_id
    try:
        with TestClient(app) as client:
            assert client.post(f"/api/v1/gmb/posts/{s.post_id}/discard", headers=_auth_header(owner)).status_code == 200
            restored = client.post(f"/api/v1/gmb/posts/{s.post_id}/restore", headers=_auth_header(owner))
            assert restored.status_code == 200, restored.text
            assert restored.json()["data"]["workflow_status"] == "GENERATED"
            assert _occ(s.occ_id) == ("CANCELLED", "SERIES_PAUSED", None)  # still paused: nothing changes yet

            assert client.post(f"/api/v1/gmb/post-series/{s.series_id}/resume", headers=_auth_header(owner)).status_code == 200
            # The draft is no longer discarded, so resume revives the never-linked slot.
            assert _occ(s.occ_id) == ("PENDING_GENERATION", None, None)

        # The worker links the restored draft instead of writing a second one (no AI call).
        assert _run_worker_generation(s.occ_id) == ("generated", 0, 1)
        assert _occ(s.occ_id) == ("AWAITING_APPROVAL", None, s.post_id)

        with TestClient(app) as client:
            back = _get_post(client, owner, s.post_id)
        assert back["workflow_status"] == "GENERATED"  # must be approved again; nothing scheduled or published
        assert back["schedule"] is None
        assert (back["series"]["status"], back["series"]["series_status"]) == ("AWAITING_APPROVAL", "ACTIVE")
    finally:
        _cleanup(s.loc)

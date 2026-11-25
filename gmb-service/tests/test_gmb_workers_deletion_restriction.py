"""H1 / M-2 (2026-11-25): gmb-service's background workers do no new
owner-scoped work for a restricted account (open deletion request, locked by a
manual hard delete, or deleted within auth-service's tombstone window), and
none at all while restriction state is UNKNOWN.

Each owner-scoped worker step now:
1. EXCLUDES restricted owners' locations inside its selection query — so their
   rows never take batch slots from active owners (no starvation);
2. claims NOTHING while the state is unknown — its rows stay due and are picked
   up on a later pass (queued work is never discarded for an outage);
3. re-checks the owner FRESH immediately before the item's Google / AI call —
   so a restriction that lands between selection and execution still stops it.

Workers covered: photo uploads, audits (schedule triggers, runs, follow-ups),
post series (scheduling, materialisation, generation, images), review/profile
sync, reply automation and post publishing (+ stale recovery). Cleanup work
(retention sweeps, mirroring, expiry, completion, stale takeovers that make no
Google call) is unchanged. `GMB_FIX_ENABLED` is not touched; the fix executor
already re-checks per item.

Three layers:
- the shared helpers against the real database (`owner_state_of`, `owner_allows`);
- every changed repository query, compiled for PostgreSQL, really carries the
  `NOT IN` exclusion;
- every worker's control flow, with its repositories, services and Google-side
  callers replaced by recording fakes (nothing reaches Google).
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
from sqlalchemy.dialects import postgresql

import app.core.account_restriction as account_restriction
import app.db.session as db_session_module
from app.core.config import get_settings
from app.models.gmb_location import GmbLocation
from app.repositories.gmb_audit_repository import GmbAuditRepository
from app.repositories.gmb_audit_schedule_repository import GmbAuditScheduleRepository
from app.repositories.gmb_location_photo_repository import GmbLocationPhotoRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_post_generation_attempt_repository import GmbPostGenerationAttemptRepository
from app.repositories.gmb_post_schedule_repository import GmbPostScheduleRepository
from app.repositories.gmb_post_series_repository import GmbPostSeriesRepository
from app.workers import (
    gmb_audit_worker,
    location_photo_worker,
    post_schedule_worker,
    post_series_worker,
    reply_automation_worker,
    review_sync_worker,
)
from sendlo_shared.account_restrictions import RestrictionState
from tests.test_automation_settings_service import _enabled_location

pytestmark = pytest.mark.asyncio

ALLOW, RESTRICTED, UNKNOWN = RestrictionState.ALLOW, RestrictionState.RESTRICTED, RestrictionState.UNKNOWN


# ---------------------------------------------------------------------------------------------------- fakes
class Gate:
    def __init__(self, states: dict | None = None, restricted=frozenset()):
        self.states, self.restricted = states or {}, restricted

    async def state(self, user_id):
        return self.states.get(uuid.UUID(str(user_id)), ALLOW)

    async def restricted_set(self):
        return None if self.restricted is None else {str(u) for u in self.restricted}


class Owners:
    """Stands in for `owner_allows`: per-item answers, recording every item asked about."""

    def __init__(self, refused=()):
        self.refused, self.asked = set(refused), []

    async def __call__(self, model, row_id, *, log_prefix):
        self.asked.append(row_id)
        return row_id not in self.refused


def _scope(value):
    async def restricted_scope(session):
        return value
    return restricted_scope


class FakeSession:
    async def commit(self):
        return None

    async def rollback(self):
        return None


def _database():
    @asynccontextmanager
    async def session_scope():
        yield FakeSession()

    class Database:
        pass

    db = Database()
    db.session_scope = session_scope
    return db


class Recorder:
    def __init__(self):
        self.calls: list[tuple] = []

    def record(self, *call):
        self.calls.append(call)

    def of(self, name):
        return [c[1:] for c in self.calls if c[0] == name]


# ---------------------------------------------------------------------------------- 1. shared helpers (real DB)
async def test_owner_state_follows_the_restriction_of_the_locations_owner(db_session, monkeypatch):
    owner = uuid.uuid4()
    location = await _enabled_location(db_session, owner)
    gate = Gate()
    monkeypatch.setattr(account_restriction, "restriction_gate", gate)

    for state in (ALLOW, RESTRICTED, UNKNOWN):
        gate.states = {owner: state}
        assert await account_restriction.owner_state_of(db_session, GmbLocation, location.id) is state

    assert await account_restriction.owner_state_of(db_session, GmbLocation, uuid.uuid4()) is ALLOW  # no such row


async def test_owner_allows_is_true_only_for_an_allowed_owner(db_session, monkeypatch):
    owner = uuid.uuid4()
    location = await _enabled_location(db_session, owner)
    gate = Gate()
    monkeypatch.setattr(account_restriction, "restriction_gate", gate)

    @asynccontextmanager
    async def scope():
        yield db_session

    monkeypatch.setattr(db_session_module.database, "session_scope", scope)
    results = {}
    for state in (ALLOW, RESTRICTED, UNKNOWN):
        gate.states = {owner: state}
        results[state] = await account_restriction.owner_allows(GmbLocation, location.id, log_prefix="test")
    assert results == {ALLOW: True, RESTRICTED: False, UNKNOWN: False}


async def test_restricted_scope_is_none_while_unknown_and_the_owners_locations_otherwise(db_session, monkeypatch):
    owner, other = uuid.uuid4(), uuid.uuid4()
    location = await _enabled_location(db_session, owner)
    monkeypatch.setattr(account_restriction, "restriction_gate", Gate(restricted=None))
    assert await account_restriction.restricted_scope(db_session) is None
    monkeypatch.setattr(account_restriction, "restriction_gate", Gate(restricted={owner}))
    assert await account_restriction.restricted_scope(db_session) == {location.id}
    monkeypatch.setattr(account_restriction, "restriction_gate", Gate(restricted={other}))
    assert location.id not in await account_restriction.restricted_scope(db_session)


# ---------------------------------------------------------------------- 2. every selection query really excludes
class CapturingSession:
    def __init__(self):
        self.statements = []

    async def scalars(self, stmt, *a, **k):
        self.statements.append(stmt)

        class _Rows(list):
            def all(self):
                return list(self)
        return _Rows()

    async def execute(self, stmt, *a, **k):
        self.statements.append(stmt)

        class _R:
            def all(self):
                return []
        return _R()


EXCLUDED = {uuid.uuid4(), uuid.uuid4()}
QUERIES = [
    ("audit schedules due", lambda s: GmbAuditScheduleRepository(s).list_due(limit=5, exclude_location_ids=EXCLUDED)),
    ("audits queued", lambda s: GmbAuditRepository(s).list_queued(limit=5, exclude_location_ids=EXCLUDED)),
    ("audit follow-ups", lambda s: GmbAuditRepository(s).list_followup_pending(limit=5, exclude_location_ids=EXCLUDED)),
    ("photos claimable", lambda s: GmbLocationPhotoRepository(s).list_claimable(
        now=__import__("datetime").datetime.now(), limit=5, exclude_location_ids=EXCLUDED)),
    ("series to materialise", lambda s: GmbPostSeriesRepository(s).list_active_for_materialize(
        limit=5, exclude_location_ids=EXCLUDED)),
    ("series generation", lambda s: GmbPostSeriesRepository(s).list_generation_candidates(
        batch=5, per_location=1, min_lead=timedelta(hours=1), exclude_location_ids=EXCLUDED)),
    ("series approved unscheduled", lambda s: GmbPostSeriesRepository(s).list_approved_unscheduled(
        limit=5, exclude_location_ids=EXCLUDED)),
    ("post image jobs", lambda s: GmbPostGenerationAttemptRepository(s).list_image_jobs(
        stale_before=__import__("datetime").datetime.now(), created_after=__import__("datetime").datetime.now(),
        max_attempts=3, limit=5, exclude_location_ids=EXCLUDED)),
    ("locations due for review sync", lambda s: GmbLocationRepository(s).get_due_for_review_sync(
        now=__import__("datetime").datetime.now(), limit=5, exclude_location_ids=EXCLUDED)),
    # H1 / M2-A: stale-claim recovery takes the oldest-first slots too.
    ("stale post publishing", lambda s: GmbPostScheduleRepository(s).list_stale_publishing(
        ttl=timedelta(minutes=5), limit=5, exclude_location_ids=EXCLUDED)),
]


@pytest.mark.parametrize("name, call", QUERIES, ids=[q[0] for q in QUERIES])
async def test_each_selection_query_carries_the_exclusion(name, call):
    session = CapturingSession()
    await call(session)
    (stmt,) = session.statements
    compiled = stmt.compile(dialect=postgresql.dialect())
    assert "NOT IN" in str(compiled), (name, str(compiled))
    bound = [v for v in compiled.params.values() if isinstance(v, (list, tuple))]
    assert any(set(v) == EXCLUDED for v in bound), (name, compiled.params)


@pytest.mark.parametrize("name, call", QUERIES, ids=[q[0] for q in QUERIES])
async def test_without_an_exclusion_the_query_is_unchanged(name, call, monkeypatch):
    session = CapturingSession()
    monkeypatch.setitem(globals(), "EXCLUDED", set())  # an empty scope = nobody restricted
    await call(session)
    assert "NOT IN" not in str(session.statements[0].compile(dialect=postgresql.dialect())), name


# ----------------------------------------------------------------------------------- 3. workers: photos
def _settings(**update):
    return get_settings().model_copy(update=update)


def _photo_world(monkeypatch, *, scope, due, owners):
    rec = Recorder()

    class Photos:
        def __init__(self, session):
            pass

        async def list_stale(self, **k):
            return []

        async def list_claimable(self, *, now, limit, exclude_location_ids=None):
            rec.record("list_claimable", exclude_location_ids)
            return list(due)

        async def claim(self, photo_id):
            rec.record("claim", photo_id)
            return uuid.uuid4()

    class Publisher:
        async def run(self, photo_id, token):
            rec.record("google_upload", photo_id)
            return "uploaded"

    async def no_retention(**k):
        return 0, 0

    monkeypatch.setattr(location_photo_worker, "database", _database())
    monkeypatch.setattr(location_photo_worker, "GmbLocationPhotoRepository", Photos)
    monkeypatch.setattr(location_photo_worker, "build_publisher", lambda session, settings, **d: Publisher())
    monkeypatch.setattr(location_photo_worker, "run_retention", no_retention)
    monkeypatch.setattr(location_photo_worker, "restricted_scope", _scope(scope))
    monkeypatch.setattr(location_photo_worker, "owner_allows", owners)
    return rec


async def test_photo_uploads_skip_restricted_owners_and_recheck_right_before_the_upload(monkeypatch):
    active, changed = uuid.uuid4(), uuid.uuid4()
    restricted_location = uuid.uuid4()
    owners = Owners(refused={changed})  # became restricted between selection and its turn
    rec = _photo_world(monkeypatch, scope={restricted_location}, due=[active, changed], owners=owners)

    await location_photo_worker.run_once(settings=_settings(gmb_location_photos_enabled=True))

    assert rec.of("list_claimable") == [({restricted_location},)]  # excluded in the query: no batch slots taken
    assert rec.of("claim") == [(active,)] and rec.of("google_upload") == [(active,)]  # the changed one: no claim
    assert set(owners.asked) == {active, changed}


async def test_photo_uploads_claim_nothing_while_restriction_state_is_unknown(monkeypatch):
    rec = _photo_world(monkeypatch, scope=None, due=[uuid.uuid4()], owners=Owners())
    await location_photo_worker.run_once(settings=_settings(gmb_location_photos_enabled=True))
    assert rec.of("list_claimable") == [] and rec.of("claim") == [] and rec.of("google_upload") == []


# ----------------------------------------------------------------------------------- audits
def _audit_world(monkeypatch, *, scope, schedules, queued, followups, owners):
    rec = Recorder()

    class Schedules:
        def __init__(self, session):
            pass

        async def list_due(self, *, limit, exclude_location_ids=None):
            rec.record("schedules_due", exclude_location_ids)
            return list(schedules)

    class Audits:
        def __init__(self, session):
            pass

        async def list_stale(self, **k):
            return []

        async def list_queued(self, *, limit, exclude_location_ids=None):
            rec.record("queued", exclude_location_ids)
            return list(queued)

        async def list_followup_pending(self, *, limit, exclude_location_ids=None):
            rec.record("followups", exclude_location_ids)
            return list(followups)

        async def claim_followup(self, audit_id):
            rec.record("followup_claimed", audit_id)

            class A:
                status = "COMPLETED"
            return A()

    class Runner:
        async def run(self, audit_id):
            rec.record("audit_run_google_and_ai", audit_id)
            return "completed"

    async def trigger(session, settings, schedule_id):
        rec.record("audit_queued_for_owner", schedule_id)
        return "triggered"

    async def sync_actions(repo, audit):
        rec.record("action_rows_written", audit)
        return {}

    async def outcome(session, settings, audit):
        return "recorded"

    async def no_retention(**k):
        return 0, 0

    for name, value in dict(database=_database(), GmbAuditScheduleRepository=Schedules, GmbAuditRepository=Audits,
                            build_runner=lambda session, settings, **d: Runner(), trigger_due_schedule=trigger,
                            sync_actions_for_audit=sync_actions, record_scheduled_outcome=outcome,
                            GmbAuditActionRepository=lambda session: object(), run_retention=no_retention,
                            restricted_scope=_scope(scope), owner_allows=owners).items():
        monkeypatch.setattr(gmb_audit_worker, name, value)
    return rec


async def test_audits_skip_restricted_owners_in_every_step_and_recheck_each_item(monkeypatch):
    sched_ok, sched_changed, audit_ok, audit_changed, fu_ok, fu_changed = (uuid.uuid4() for _ in range(6))
    excluded = {uuid.uuid4()}
    owners = Owners(refused={sched_changed, audit_changed, fu_changed})
    rec = _audit_world(monkeypatch, scope=excluded, schedules=[sched_ok, sched_changed], queued=[audit_ok, audit_changed],
                       followups=[fu_ok, fu_changed], owners=owners)

    await gmb_audit_worker.run_once(settings=_settings(gmb_audit_schedules_enabled=True))

    assert rec.of("schedules_due") == [(excluded,)] and rec.of("queued") == [(excluded,)]
    assert rec.of("followups") == [(excluded,)]
    assert rec.of("audit_queued_for_owner") == [(sched_ok,)]  # no new audit row for the changed owner
    assert rec.of("audit_run_google_and_ai") == [(audit_ok,)]  # no Google read / AI call for it
    assert rec.of("followup_claimed") == [(fu_ok,)]  # no Action Center rows for it


async def test_audits_do_nothing_owner_scoped_while_restriction_state_is_unknown(monkeypatch):
    rec = _audit_world(monkeypatch, scope=None, schedules=[uuid.uuid4()], queued=[uuid.uuid4()],
                       followups=[uuid.uuid4()], owners=Owners())
    await gmb_audit_worker.run_once(settings=_settings(gmb_audit_schedules_enabled=True))
    for step in ("schedules_due", "queued", "followups", "audit_queued_for_owner", "audit_run_google_and_ai",
                 "followup_claimed"):
        assert rec.of(step) == [], step


# ----------------------------------------------------------------------------------- post series
def _series_world(monkeypatch, *, scope, materialize, candidates, image_posts, owners):
    rec = Recorder()

    class Service:
        async def mirror_schedules(self, *, limit):
            rec.record("mirror")
            return 0

        async def schedule_approved(self, *, limit, exclude_location_ids=None):
            rec.record("schedule_approved", exclude_location_ids)
            return 0

        async def expire(self):
            rec.record("expire")
            return 0

        async def materialize_series(self, series_id):
            rec.record("occurrences_created", series_id)
            return 1

        async def recover_generation(self, occ_id, token):
            return "recovered"

        async def run_generation(self, occ_id):
            rec.record("ai_generation", occ_id)
            return "generated"

        async def complete_series(self, series_id):
            rec.record("complete")
            return False

    class Series:
        def __init__(self, session):
            pass

        async def list_active_for_materialize(self, *, limit, exclude_location_ids=None):
            rec.record("materialize_list", exclude_location_ids)
            return list(materialize)

        async def list_stale_generating(self, **k):
            return []

        async def list_generation_candidates(self, *, batch, per_location, min_lead, exclude_location_ids=None):
            rec.record("generation_list", exclude_location_ids)
            return list(candidates)

        async def list_active_with_end_condition(self, *, limit):
            return []

    async def build(session, settings, **d):
        return Service()

    async def image_jobs(*, settings, session_scope, service_factory, exclude_location_ids=None, allow=None):
        rec.record("image_list", exclude_location_ids)
        done = 0
        for post_id in image_posts:
            if allow is None or await allow(post_id):
                rec.record("ai_image", post_id)
                done += 1
        return done

    for name, value in dict(database=_database(), build_series_service=build, GmbPostSeriesRepository=Series,
                            run_image_jobs_once=image_jobs, restricted_scope=_scope(scope), owner_allows=owners).items():
        monkeypatch.setattr(post_series_worker, name, value)
    return rec


async def test_post_series_skip_restricted_owners_and_recheck_before_ai_work(monkeypatch):
    s_ok, s_changed, o_ok, o_changed, p_ok, p_changed = (uuid.uuid4() for _ in range(6))
    excluded = {uuid.uuid4()}
    rec = _series_world(monkeypatch, scope=excluded, materialize=[s_ok, s_changed],
                        candidates=[(o_ok, s_ok), (o_changed, s_ok)], image_posts=[p_ok, p_changed],
                        owners=Owners(refused={s_changed, o_changed, p_changed}))

    await post_series_worker.run_once(settings=_settings(), store=object(), redis=object())

    assert rec.of("schedule_approved") == [(excluded,)] and rec.of("materialize_list") == [(excluded,)]
    assert rec.of("generation_list") == [(excluded,)] and rec.of("image_list") == [(excluded,)]
    assert rec.of("occurrences_created") == [(s_ok,)]
    assert rec.of("ai_generation") == [(o_ok,)] and rec.of("ai_image") == [(p_ok,)]
    assert rec.of("mirror") and rec.of("expire")  # bookkeeping still runs


async def test_post_series_do_no_owner_work_while_unknown_but_still_do_bookkeeping(monkeypatch):
    rec = _series_world(monkeypatch, scope=None, materialize=[uuid.uuid4()], candidates=[(uuid.uuid4(), uuid.uuid4())],
                        image_posts=[uuid.uuid4()], owners=Owners())
    await post_series_worker.run_once(settings=_settings(), store=object(), redis=object())
    for step in ("schedule_approved", "materialize_list", "generation_list", "image_list", "occurrences_created",
                 "ai_generation", "ai_image"):
        assert rec.of(step) == [], step
    assert rec.of("mirror") and rec.of("expire") and rec.of("complete") == []  # completion list was empty


# ----------------------------------------------------------------------------------- review sync
def _review_world(monkeypatch, *, scope, due, owners):
    rec = Recorder()

    class Loc:
        def __init__(self, i):
            self.id = i

    class Locations:
        def __init__(self, session):
            pass

        async def get_due_for_review_sync(self, *, now, limit, exclude_location_ids=None):
            rec.record("due_list", exclude_location_ids)
            return [Loc(i) for i in due]

    class Reviews:
        def __init__(self, session):
            pass

        async def delete_expired_reviews(self, *, now):
            rec.record("retention_cleanup")
            return 0

    async def sync_one(location_id, *, settings):
        rec.record("google_sync", location_id)

    for name, value in dict(database=_database(), GmbLocationRepository=Locations, GmbReviewRepository=Reviews,
                            _sync_one_location=sync_one, restricted_scope=_scope(scope), owner_allows=owners).items():
        monkeypatch.setattr(review_sync_worker, name, value)
    return rec


async def test_review_sync_skips_restricted_owners_and_rechecks_each_location(monkeypatch):
    ok, changed = uuid.uuid4(), uuid.uuid4()
    excluded = {uuid.uuid4()}
    rec = _review_world(monkeypatch, scope=excluded, due=[ok, changed], owners=Owners(refused={changed}))
    await review_sync_worker.run_once(settings=_settings())
    assert rec.of("due_list") == [(excluded,)] and rec.of("google_sync") == [(ok,)]
    assert rec.of("retention_cleanup")


async def test_review_sync_does_not_sync_while_unknown_but_retention_cleanup_still_runs(monkeypatch):
    rec = _review_world(monkeypatch, scope=None, due=[uuid.uuid4()], owners=Owners())
    await review_sync_worker.run_once(settings=_settings())
    assert rec.of("due_list") == [] and rec.of("google_sync") == [] and rec.of("retention_cleanup")


# ----------------------------------------------------------------------------------- reply automation
async def test_reply_automation_rechecks_each_owner_before_generating_and_publishing(monkeypatch):
    loc_ok, loc_changed = uuid.uuid4(), uuid.uuid4()
    rec = Recorder()

    class Loc:
        def __init__(self, i):
            self.id = i

    class Review:
        def __init__(self):
            self.id = uuid.uuid4()

    class Locations:
        def __init__(self, session):
            pass

        async def list_enabled_for_reply_automation(self, *, now, limit, exclude_user_ids=None):
            return [Loc(loc_ok), Loc(loc_changed)]

    class Reviews:
        def __init__(self, session):
            pass

        async def list_eligible_for_automation(self, location_id, **k):
            return [Review()]

    async def process(review_id, location_id, *, settings):
        rec.record("ai_and_google_publish", location_id)
        return {"status": "published"}

    for name, value in dict(database=_database(), GmbLocationRepository=Locations, GmbReviewRepository=Reviews,
                            _process_one_review=process, restriction_gate=Gate(),
                            owner_allows=Owners(refused={loc_changed})).items():
        monkeypatch.setattr(reply_automation_worker, name, value)

    await reply_automation_worker.run_once(settings=_settings())

    assert rec.of("ai_and_google_publish") == [(loc_ok,)]


# ----------------------------------------------------------------------------------- post publishing
def _post_world(monkeypatch, *, stale, due=(), restricted=frozenset(), restricted_locations=frozenset(), owners=None):
    """`stale` / `due`: (schedule_id, location_id) rows, oldest first. The fake repository honours the
    `exclude_location_ids` and `limit` it is given exactly as the SQL does (NOT IN, ORDER BY claimed_at, LIMIT)."""
    rec = Recorder()

    class Service:
        async def mark_overdue(self):
            rec.record("mark_overdue")
            return 0

        async def run_due(self, schedule_id):
            rec.record("google_publish", schedule_id)
            return "published"

        async def recover_stale(self, schedule_id, token):
            rec.record("google_reconcile", schedule_id)
            return "recovered"

    def _select(rows, exclude, limit):
        return [(sid, loc) for sid, loc in rows if not (exclude and loc in exclude)][:limit]

    class Schedules:
        def __init__(self, session):
            pass

        async def list_stale_publishing(self, *, ttl, limit, exclude_location_ids=None):
            rec.record("stale_list", exclude_location_ids, limit)
            return [(sid, uuid.uuid4()) for sid, _loc in _select(stale, exclude_location_ids, limit)]

        async def list_due(self, *, batch_size, per_location_max, exclude_location_ids=None):
            rec.record("due_list", exclude_location_ids)
            return _select(due, exclude_location_ids, batch_size)

    async def locations_of(session, restricted_ids):
        return set(restricted_locations)

    for name, value in dict(database=_database(), build_schedule_service=lambda session, settings, **d: Service(),
                            GmbPostScheduleRepository=Schedules, restriction_gate=Gate(restricted=restricted),
                            restricted_location_ids=locations_of, owner_allows=owners or Owners()).items():
        monkeypatch.setattr(post_schedule_worker, name, value)
    return rec


async def test_post_publishing_and_stale_recovery_recheck_the_owner_before_google(monkeypatch):
    due_ok, due_changed, stale_ok, stale_changed = (uuid.uuid4() for _ in range(4))
    loc = uuid.uuid4()
    rec = _post_world(monkeypatch, stale=[(stale_ok, loc), (stale_changed, loc)], due=[(due_ok, loc), (due_changed, loc)],
                      owners=Owners(refused={due_changed, stale_changed}))

    worked = await post_schedule_worker.run_once(settings=_settings())

    assert rec.of("google_publish") == [(due_ok,)] and rec.of("google_reconcile") == [(stale_ok,)]
    assert worked == 2  # M2-A: the two deferred items are not counted as work


async def test_restricted_owners_stale_rows_are_excluded_from_the_recovery_query(monkeypatch):
    """M2-A: restricted owners' stale PUBLISHING rows never reach recovery and never take its slots."""
    owner = uuid.uuid4()
    restricted_loc, active_loc = uuid.uuid4(), uuid.uuid4()
    restricted_rows = [(uuid.uuid4(), restricted_loc) for _ in range(3)]
    active_row = (uuid.uuid4(), active_loc)
    rec = _post_world(monkeypatch, stale=restricted_rows + [active_row], restricted={owner},
                      restricted_locations={restricted_loc})

    worked = await post_schedule_worker.run_once(settings=_settings(gmb_post_schedule_batch_size=2))

    assert rec.of("stale_list") == [({restricted_loc}, 2)]  # the exclusion is IN the selection query
    assert rec.of("google_reconcile") == [(active_row[0],)]
    assert worked == 1


async def test_a_mixed_owner_batch_cannot_starve_active_owners_stale_recovery(monkeypatch):
    """M2-A: more restricted stale rows than the batch size, all OLDER than the active owners' ones (oldest-first
    selection) — before the fix they filled every slot on every pass; now the active owners' rows are recovered."""
    owner = uuid.uuid4()
    restricted_loc, active_a, active_b = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    restricted_rows = [(uuid.uuid4(), restricted_loc) for _ in range(5)]
    active_rows = [(uuid.uuid4(), active_a), (uuid.uuid4(), active_b)]
    rec = _post_world(monkeypatch, stale=restricted_rows + active_rows, restricted={owner},
                      restricted_locations={restricted_loc})

    for _ in range(3):  # every pass, not just the first
        await post_schedule_worker.run_once(settings=_settings(gmb_post_schedule_batch_size=2))

    reconciled = {sid for (sid,) in rec.of("google_reconcile")}
    assert reconciled == {sid for sid, _ in active_rows}
    assert not reconciled & {sid for sid, _ in restricted_rows}


async def test_unknown_restriction_state_selects_claims_and_mutates_no_stale_row(monkeypatch):
    stale = [(uuid.uuid4(), uuid.uuid4()) for _ in range(3)]
    owners = Owners()
    rec = _post_world(monkeypatch, stale=stale, due=[(uuid.uuid4(), uuid.uuid4())], restricted=None, owners=owners)

    worked = await post_schedule_worker.run_once(settings=_settings())

    assert rec.of("stale_list") == [] and rec.of("due_list") == []  # nothing selected: no claim, no takeover
    assert rec.of("google_reconcile") == [] and rec.of("google_publish") == []
    assert owners.asked == []
    assert worked == 0  # -> run_forever sleeps (`if processed == 0`), no tight loop


async def test_a_pass_of_only_deferred_items_reports_no_work_so_the_loop_sleeps(monkeypatch):
    """M2-A: the owner became restricted after selection — every item is refused by the per-item check. The pass
    must return 0, which is `run_forever`'s only condition for sleeping."""
    stale_id, due_id = uuid.uuid4(), uuid.uuid4()
    rec = _post_world(monkeypatch, stale=[(stale_id, uuid.uuid4())], due=[(due_id, uuid.uuid4())],
                      owners=Owners(refused={stale_id, due_id}))

    worked = await post_schedule_worker.run_once(settings=_settings())

    assert worked == 0
    assert rec.of("google_reconcile") == [] and rec.of("google_publish") == []


async def test_active_owners_stale_rows_still_recover_when_nobody_is_restricted(monkeypatch):
    stale = [(uuid.uuid4(), uuid.uuid4()) for _ in range(3)]
    rec = _post_world(monkeypatch, stale=stale)

    worked = await post_schedule_worker.run_once(settings=_settings())

    assert rec.of("stale_list") == [(set(), get_settings().gmb_post_schedule_batch_size)]
    assert [sid for (sid,) in rec.of("google_reconcile")] == [sid for sid, _ in stale]
    assert worked == 3

"""Task 9B (part B): work left behind by ownership changes that happened BEFORE Task 9.

Such a transfer only changed `gmb_accounts.user_id`: the previous owner's consents, automatic modes, series, scheduled
posts, audit schedules, queued audits and photo uploads all stayed in place. Nothing here deletes or moves that data.
What is proven:

  * the read-only report finds every kind, counts it per account, and writes nothing;
  * none of it runs for the new owner: audit schedules pause instead of queuing, queued audits end
    (`ownership_changed`) before any Google or AI call, series pause (`OWNERSHIP_CHANGED`) before generating, and
    the Task 9 checks keep consents, photos and scheduled posts from acting.

Rollback `db_session`, fake Google.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError

from app.core.config import get_settings
from app.models.gmb_account import GmbAccount
from app.models.gmb_audit import GmbAudit
from app.models.gmb_audit_schedule import GmbAuditSchedule
from app.models.gmb_location_photo import GmbLocationPhoto
from app.models.gmb_post_schedule import GmbPostSchedule
from app.models.gmb_post_series import GmbPostSeries, GmbPostSeriesOccurrence
from app.models.post_automation_consent import GmbPostAutomationConsent
from app.models.reply_automation_consent import GmbReplyAutomationConsent
from app.repositories.gmb_audit_repository import GmbAuditRepository
from app.repositories.gmb_location_photo_repository import GmbLocationPhotoRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.post_automation_consent_repository import GmbPostAutomationConsentRepository
from app.repositories.reply_automation_consent_repository import GmbReplyAutomationConsentRepository
from app.scripts import ownership_history_report
from app.services.gmb_audit_schedule_service import trigger_due_schedule
from app.services.image.photo_storage import LocationPhotoStore
from app.workers import gmb_audit_worker, location_photo_worker
from sendlo_shared.exceptions import ConflictException
from sendlo_shared.utils import utcnow
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.image_test_utils import FakeMinio, settings_with
from tests.schedule_test_utils import graph as schedule_graph
from tests.series_test_utils import DistinctTextGenerator, SeededLocation, graph as series_graph
from tests.series_test_utils import insert_occurrence, insert_series
from tests.test_gmb_ownership_transfer import _fresh, _photo, _previous_owner_with_everything

pytestmark = pytest.mark.asyncio

_SCHEDULES_ON = get_settings().model_copy(update={"gmb_audit_ai_provider": "template", "gmb_audit_schedules_enabled": True})


async def _historical_transfer(db, *, bucket=None):
    """A's whole setup, then the account moved to B the way it did before Task 9: no clean-up at all."""
    google = FakeGoogleBusinessProfileClient(google_user_id=f"g-hist-{uuid.uuid4().hex[:8]}")
    w = await _previous_owner_with_everything(db, google)
    b = uuid.uuid4()
    await db.execute(update(GmbAccount).where(GmbAccount.id == w["account_id"]).values(user_id=b, connected=True))
    await db.commit()
    return google, w, b


# --------------------------------------------------------------------------------------------- the dry-run report
async def test_the_report_counts_every_kind_of_previous_owner_work_and_writes_nothing(db_session):
    google, w, b = await _historical_transfer(db_session)
    ids = _ids(w)
    snapshot = await _statuses_of(db_session, ids)

    report = await ownership_history_report.collect(db_session, details=True)
    entry = next(e for e in report["accounts"] if e["gmb_account_id"] == str(w["account_id"]))
    assert report["read_only"] is True
    assert entry["current_owner_id"] == str(b) and entry["other_user_ids"] == [str(w["a"])]
    assert entry["counts"] == {
        "reply_consents": 1, "post_consents": 1, "audit_schedules": 1, "audits": 1,
        "photos": 2,  # QUEUED and UPLOADING; PUBLISHED and FAILED are history, not pending work
        "post_schedules": 1, "post_series": 1, "series_occurrences": 1,
        "automatic_replies_without_owner_consent": 1, "automatic_posts_without_owner_consent": 1,
    }
    assert {i["id"] for i in entry["items"]["photos"]} == {str(w["photos"]["QUEUED"].id), str(w["photos"]["UPLOADING"].id)}
    assert entry["items"]["audits"] == [{"id": str(w["queued_audit"].id), "gmb_location_id": str(w["location"].id)}]

    with pytest.raises(DBAPIError, match="read-only transaction"):  # the report's transaction can't write
        await db_session.execute(update(GmbAccount).where(GmbAccount.id == w["account_id"]).values(email="x"))
    await db_session.rollback()
    assert await _statuses_of(db_session, ids) == snapshot


async def test_the_report_ignores_work_of_the_current_owner(db_session):
    google = FakeGoogleBusinessProfileClient(google_user_id=f"g-hist-{uuid.uuid4().hex[:8]}")
    w = await _previous_owner_with_everything(db_session, google)
    await db_session.execute(update(GmbAccount).where(GmbAccount.id == w["account_id"]).values(connected=True))
    await db_session.commit()  # same owner reconnected: nothing is "left behind"
    report = await ownership_history_report.collect(db_session)
    assert str(w["account_id"]) not in {e["gmb_account_id"] for e in report["accounts"]}
    await db_session.rollback()


def _ids(w) -> tuple:
    return (
        ("reply", GmbReplyAutomationConsent, w["reply"].id), ("post", GmbPostAutomationConsent, w["post"].id),
        ("series", GmbPostSeries, w["series"].id), ("occurrence", GmbPostSeriesOccurrence, w["occurrence"].id),
        ("scheduled", GmbPostSchedule, w["scheduled"].id), ("audit_schedule", GmbAuditSchedule, w["audit_schedule"].id),
        ("queued_audit", GmbAudit, w["queued_audit"].id),
    )


async def _statuses_of(db, ids) -> dict:
    rows = {}
    for name, model, row_id in ids:
        row = await _fresh(db, model, row_id)
        rows[name] = (getattr(row, "status", None), getattr(row, "revoked_at", None), row.updated_at)
    return rows


# ------------------------------------------------------------------------------- runtime safeguards: audits
async def test_a_previous_owners_audit_schedule_never_queues_an_audit(db_session):
    google, w, b = await _historical_transfer(db_session)
    await db_session.execute(update(GmbAudit).where(GmbAudit.id == w["queued_audit"].id)
                             .values(status="FAILED", failure_reason="internal_error"))  # free the location's slot
    await db_session.execute(update(GmbAuditSchedule).where(GmbAuditSchedule.id == w["audit_schedule"].id)
                             .values(next_run_at=utcnow() - timedelta(minutes=1)))
    await db_session.commit()

    outcome = await trigger_due_schedule(db_session, _SCHEDULES_ON, w["audit_schedule"].id)
    assert outcome != "queued"
    schedule = await _fresh(db_session, GmbAuditSchedule, w["audit_schedule"].id)
    assert schedule.status == "PAUSED"  # existing behaviour: the schedule's user no longer owns the location
    queued = list(await db_session.scalars(select(GmbAudit.id).where(
        GmbAudit.gmb_location_id == w["location"].id, GmbAudit.status == "QUEUED")))
    assert queued == []


async def test_a_previous_owners_queued_audit_ends_before_any_google_or_ai_call(db_session):
    google, w, b = await _historical_transfer(db_session)
    runner = gmb_audit_worker.build_runner(db_session, _SCHEDULES_ON, google=google)

    collected = []

    async def never(**kwargs):
        collected.append(kwargs["account"].user_id)
        raise AssertionError("collected Google data for the previous owner's audit")

    runner._collector.collect = never
    audit_id = w["queued_audit"].id
    assert await runner.run(audit_id) == "failed"
    assert collected == []  # no Google collection, so no AI analysis either
    audit = await _fresh(db_session, GmbAudit, audit_id)
    assert (audit.status, audit.failure_reason, audit.user_id) == ("FAILED", "ownership_changed", w["a"])
    # the location is free again for the new owner's own audit
    assert await GmbAuditRepository(db_session).get_active_for_location(w["location"].id) is None


async def test_the_new_owners_own_audit_still_runs_past_the_check(db_session):
    google, w, b = await _historical_transfer(db_session)
    await db_session.execute(update(GmbAudit).where(GmbAudit.id == w["queued_audit"].id).values(user_id=b))
    await db_session.commit()
    runner = gmb_audit_worker.build_runner(db_session, _SCHEDULES_ON, google=google)
    collected = []

    async def stop_after_check(**kwargs):
        collected.append(kwargs["account"].user_id)
        raise RuntimeError("stop here")

    runner._collector.collect = stop_after_check
    audit_id = w["queued_audit"].id
    await runner.run(audit_id)  # the RuntimeError ends it as internal_error (rolls back first)
    assert collected == [b]  # reached collection: the check refuses only someone else's audit
    assert (await _fresh(db_session, GmbAudit, audit_id)).failure_reason != "ownership_changed"


# ------------------------------------------------------------------------------- runtime safeguards: series
async def _historical_series(db):
    google, w, b = await _historical_transfer(db)
    loc = SeededLocation(w["a"], w["account_id"], w["location"].id, w["location"].google_location_resource)
    occurrence = await insert_occurrence(db, w["series"], date.today() + timedelta(days=3))
    await db.commit()
    generator = DistinctTextGenerator()
    return w, b, loc, occurrence, generator, await series_graph(db, generator=generator)


async def test_a_previous_owners_series_never_generates_a_draft(db_session):
    w, b, loc, occurrence, generator, svc = await _historical_series(db_session)
    outcome = await svc.run_generation(occurrence.id)
    assert outcome in ("series_inactive", "claim_lost") and generator.calls == 0
    occ = await _fresh(db_session, GmbPostSeriesOccurrence, occurrence.id)
    assert occ.status == "PENDING_GENERATION" and occ.post_id is None


async def test_a_previous_owners_series_pauses_instead_of_materialising(db_session):
    w, b, loc, occurrence, generator, svc = await _historical_series(db_session)
    assert await svc.materialize_series(w["series"].id) == 0
    series = await _fresh(db_session, GmbPostSeries, w["series"].id)
    assert (series.status, series.paused_reason) == ("PAUSED", "OWNERSHIP_CHANGED")  # kept, not deleted
    with pytest.raises(ConflictException):  # the new owner can't restart someone else's series as is
        await svc.resume(user_id=b, series_id=w["series"].id)
    assert generator.calls == 0


async def test_the_new_owners_own_series_is_unaffected(db_session):
    google, w, b = await _historical_transfer(db_session)
    loc = SeededLocation(b, w["account_id"], w["location"].id, w["location"].google_location_resource)
    await db_session.execute(update(GmbPostSeries).where(GmbPostSeries.id == w["series"].id).values(status="CANCELLED"))
    own = await insert_series(db_session, loc, start_date=date.today())
    await db_session.commit()
    svc = await series_graph(db_session, generator=DistinctTextGenerator())
    assert await svc.materialize_series(own.id) > 0
    assert (await _fresh(db_session, GmbPostSeries, own.id)).status == "ACTIVE"


# ------------------------------------------------------------- runtime safeguards from Task 9, on historical rows
async def test_previous_owners_consents_authorise_nothing(db_session):
    google, w, b = await _historical_transfer(db_session)
    assert await GmbReplyAutomationConsentRepository(db_session).get_active(w["location"].id, now=utcnow()) is None
    assert await GmbPostAutomationConsentRepository(db_session).get_current(w["location"].id, by_owner=True) is None
    enabled = await GmbLocationRepository(db_session).list_enabled_for_reply_automation(now=utcnow(), limit=10_000)
    assert w["location"].id not in {getattr(x, "id", x) for x in enabled}


async def test_a_previous_owners_queued_photo_is_never_sent(db_session):
    google, bucket = FakeGoogleBusinessProfileClient(google_user_id=f"g-hist-{uuid.uuid4().hex[:8]}"), FakeMinio()
    _, w, b = await _historical_transfer(db_session)
    photo = await _photo(db_session, w["location"], w["a"], bucket=bucket)
    await db_session.commit()
    token = await GmbLocationPhotoRepository(db_session).claim(photo.id)
    await db_session.commit()
    publisher = location_photo_worker.build_publisher(
        db_session, settings_with(gmb_location_photos_enabled=True), google=google,
        store=LocationPhotoStore(get_settings(), storage=bucket))
    assert await publisher.run(photo.id, token) == "failed"
    row = await _fresh(db_session, GmbLocationPhoto, photo.id)
    assert (row.status, row.failure_reason) == ("FAILED", "OWNERSHIP_CHANGED") and google.media_call_log == []


async def test_a_previous_owners_scheduled_post_is_never_published(db_session):
    google, w, b = await _historical_transfer(db_session)
    await db_session.execute(update(GmbPostSchedule).where(GmbPostSchedule.id == w["scheduled"].id)
                             .values(scheduled_for=utcnow() - timedelta(minutes=1)))
    await db_session.commit()
    client = FakeGoogleBusinessProfileClient()
    assert await schedule_graph(db_session, client=client).run_due(w["scheduled"].id) == "failed"
    sched = await _fresh(db_session, GmbPostSchedule, w["scheduled"].id)
    assert (sched.status, sched.failure_reason) == ("FAILED", "OWNERSHIP_CHANGED") and client.create_local_post_calls == 0


async def test_the_report_module_is_read_only_by_construction():
    with open(ownership_history_report.__file__, encoding="utf-8") as handle:
        code = handle.read()
    for word in ("insert(", "update(", "delete(", "commit(", "flush("):
        assert word not in code, word
    assert "SET TRANSACTION READ ONLY" in code

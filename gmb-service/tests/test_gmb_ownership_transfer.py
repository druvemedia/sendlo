"""Audit XS-01: a Google account disconnected by one Sendlo user and then connected by another.

Before the fix the row simply changed `user_id`: the previous owner's reply and post consents, AUTO modes, post series,
scheduled posts, audit schedules and queued photos all kept running for the new owner, who had agreed to none of it.
Now the reconnect stops that work in the same transaction (`ownership_transition.stop_previous_owner_work`), every
consent check compares the grantor with the CURRENT owner, and workers that already claimed work check the owner
again before they call Google. History is kept; nothing is moved to the new owner.

Runs against the real schema with the rollback `db_session`; Google is the fake client.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import select, update

from app.models.automation_settings import GmbAutomationSettings
from app.models.gmb_account import GmbAccount
from app.models.gmb_audit import GmbAudit
from app.models.gmb_audit_schedule import GmbAuditSchedule
from app.models.gmb_location_photo import GmbLocationPhoto
from app.models.gmb_post_schedule import GmbPostSchedule
from app.models.gmb_post_series import GmbPostSeries, GmbPostSeriesOccurrence
from app.models.post_automation_consent import GmbPostAutomationConsent
from app.models.reply_automation_consent import GmbReplyAutomationConsent
from app.repositories.automation_settings_repository import AutomationSettingsRepository
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_audit_repository import GmbAuditRepository
from app.repositories.gmb_location_photo_repository import GmbLocationPhotoRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.repositories.post_automation_consent_repository import GmbPostAutomationConsentRepository
from app.repositories.reply_automation_consent_repository import GmbReplyAutomationConsentRepository
from app.schemas.automation_consent import CONSENT_TEXT_VERSION
from app.schemas.post_automation import POST_CONSENT_TEXT_VERSION
from app.services.image.photo_storage import LocationPhotoStore
from app.services.oauth_service import GmbOAuthService
from app.services.post_automation_service import PostAutomationService
from app.services.reply_automation_consent_service import GmbReplyConsentService
from app.core.config import get_settings
from app.workers import location_photo_worker
from sendlo_shared.utils import utcnow
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.image_test_utils import FakeMinio, make_image, settings_with
from tests.schedule_test_utils import graph as schedule_graph
from tests.schedule_test_utils import insert_schedule, seed_post
from tests.series_test_utils import SeededLocation, insert_occurrence, insert_series
from tests.test_gmb_post_publishing_service import _enabled_location

pytestmark = pytest.mark.asyncio


def _oauth(db, google) -> GmbOAuthService:
    return GmbOAuthService(settings=get_settings(), oauth_state_repo=OAuthStateRepository(db),
                           gmb_account_repo=GmbAccountRepository(db), google_client=google)


async def _connect(db, google, user_id) -> GmbAccount:
    service = _oauth(db, google)
    state = (await service.create_connect_request(user_id=user_id)).split("state=")[1]
    account = await service.handle_callback(code="auth-code", state=state)
    await db.commit()
    return account


async def _disconnect(db, account_id) -> None:
    await db.execute(update(GmbAccount).where(GmbAccount.id == account_id).values(connected=False))
    await db.commit()


async def _fresh(db, model, row_id):
    return await db.scalar(select(model).where(model.id == row_id).execution_options(populate_existing=True))


async def _photo(db, location, owner, status="QUEUED", bucket=None) -> GmbLocationPhoto:
    photo = GmbLocationPhoto(
        id=uuid.uuid4(), gmb_location_id=location.id, uploaded_by_user_id=owner, category="INTERIOR", status=status,
        object_key=None, content_sha256=uuid.uuid4().hex * 2, width=800, height=600, size_bytes=1, attempt_count=0,
    )
    if bucket is not None:
        photo.object_key = f"{location.id}/{photo.id}.jpg"
        await bucket.store(key=photo.object_key, data=make_image(800, 600), content_type="image/jpeg")
    db.add(photo)
    await db.flush()
    return photo


async def _previous_owner_with_everything(db, google):
    """Owner A with consents, AUTO modes, a series with an open occurrence, a scheduled post, an audit schedule with
    a queued run, and photos in several states; then A disconnects."""
    a = uuid.uuid4()
    location = await _enabled_location(db, a, client=google)
    account_id = location.gmb_account_id
    now = utcnow()
    settings = AutomationSettingsRepository(db)
    await settings.set_reply_mode(location.id, "AUTO_4_5")
    await settings.set_post_mode(location.id, "AUTO_SERIES")
    reply = await GmbReplyAutomationConsentRepository(db).create(
        gmb_location_id=location.id, granted_by_user_id=a, mode="AUTO_4_5", min_rating=4,
        consent_text_version=CONSENT_TEXT_VERSION, effective_from=now, granted_at=now)
    post = await GmbPostAutomationConsentRepository(db).create(
        gmb_location_id=location.id, granted_by_user_id=a, consent_text_version=POST_CONSENT_TEXT_VERSION, granted_at=now)
    seeded = SeededLocation(a, account_id, location.id, location.google_location_resource)
    series = await insert_series(db, seeded)
    occurrence = await insert_occurrence(db, series, date.today() + timedelta(days=1))
    scheduled = await insert_schedule(db, await seed_post(db, owner_id=a, location_id=location.id), minutes_ago=-120)
    audit_schedule = GmbAuditSchedule(
        user_id=a, gmb_location_id=location.id, status="ACTIVE", interval_weeks=1, weekday=0, local_time="09:00",
        time_zone="UTC", anchor_date=date.today(), next_run_at=now + timedelta(days=1))
    db.add(audit_schedule)
    await db.flush()
    queued_audit = await GmbAuditRepository(db).insert(user_id=a, location_id=location.id, engine_version="1",
                                                       catalog_version="1", schedule_id=audit_schedule.id,
                                                       scheduled_for=now)
    photos = {s: await _photo(db, location, a, status=s) for s in ("QUEUED", "UPLOADING", "PUBLISHED", "FAILED")}
    await db.commit()
    await _disconnect(db, account_id)
    return dict(a=a, location=location, account_id=account_id, reply=reply, post=post, series=series,
                occurrence=occurrence, scheduled=scheduled, audit_schedule=audit_schedule, queued_audit=queued_audit,
                photos=photos)


async def test_a_new_owner_starts_with_none_of_the_previous_owners_automation(db_session):
    google = FakeGoogleBusinessProfileClient(google_user_id=f"g-xfer-{uuid.uuid4().hex[:8]}")
    w = await _previous_owner_with_everything(db_session, google)
    b = uuid.uuid4()

    account = await _connect(db_session, google, b)
    assert account.id == w["account_id"] and account.user_id == b and account.connected
    db = db_session

    for consent in (await _fresh(db, GmbReplyAutomationConsent, w["reply"].id),
                    await _fresh(db, GmbPostAutomationConsent, w["post"].id)):
        assert consent.revoked_at is not None and consent.revoked_by_user_id is None  # kept as a record
        assert consent.granted_by_user_id == w["a"]  # never re-attributed to the new owner
    settings = await db.scalar(select(GmbAutomationSettings).where(GmbAutomationSettings.gmb_location_id == w["location"].id)
                               .execution_options(populate_existing=True))
    assert (settings.reply_mode, settings.post_mode) == ("APPROVAL_REQUIRED", "APPROVAL_REQUIRED")
    assert settings.status.value == "AUTOMATION_ENABLED"  # the new owner's manual drafts still work

    assert (await _fresh(db, GmbPostSeries, w["series"].id)).status == "CANCELLED"
    occ = await _fresh(db, GmbPostSeriesOccurrence, w["occurrence"].id)
    assert (occ.status, occ.failure_reason) == ("CANCELLED", "OWNERSHIP_CHANGED")
    sched = await _fresh(db, GmbPostSchedule, w["scheduled"].id)
    assert (sched.status, sched.failure_reason) == ("CANCELLED", "OWNERSHIP_CHANGED")
    audit_schedule = await _fresh(db, GmbAuditSchedule, w["audit_schedule"].id)
    assert audit_schedule.status == "CANCELLED" and audit_schedule.next_run_at is None
    assert await _fresh(db, GmbAudit, w["queued_audit"].id) is None  # a queued run holds no data

    states = {s: await _fresh(db, GmbLocationPhoto, p.id) for s, p in w["photos"].items()}
    assert (states["QUEUED"].status, states["QUEUED"].failure_reason) == ("FAILED", "OWNERSHIP_CHANGED")
    assert states["QUEUED"].failure_retryable is False
    assert states["UPLOADING"].status == "UPLOADING"  # its worker checks the owner itself (below)
    assert states["PUBLISHED"].status == "PUBLISHED" and states["FAILED"].failure_reason is None  # history kept

    # nothing the previous owner granted authorises anything now
    assert await GmbReplyAutomationConsentRepository(db).get_active(w["location"].id, now=utcnow()) is None
    assert await GmbPostAutomationConsentRepository(db).get_current(w["location"].id, by_owner=True) is None
    enabled = await GmbLocationRepository(db).list_enabled_for_reply_automation(now=utcnow(), limit=10_000)
    assert w["location"].id not in {getattr(x, "id", x) for x in enabled}


async def test_the_same_owner_reconnecting_keeps_everything(db_session):
    google = FakeGoogleBusinessProfileClient(google_user_id=f"g-xfer-{uuid.uuid4().hex[:8]}")
    w = await _previous_owner_with_everything(db_session, google)
    await _connect(db_session, google, w["a"])
    db = db_session
    assert (await _fresh(db, GmbReplyAutomationConsent, w["reply"].id)).revoked_at is None
    assert (await _fresh(db, GmbPostSeries, w["series"].id)).status == "ACTIVE"
    assert (await _fresh(db, GmbPostSchedule, w["scheduled"].id)).status == "SCHEDULED"
    assert (await _fresh(db, GmbAuditSchedule, w["audit_schedule"].id)).status == "ACTIVE"
    assert (await _fresh(db, GmbLocationPhoto, w["photos"]["QUEUED"].id)).status == "QUEUED"
    assert await GmbReplyAutomationConsentRepository(db).get_active(w["location"].id, now=utcnow()) is not None


async def test_the_owner_change_and_the_stopped_work_commit_together_or_not_at_all(db_session, monkeypatch):
    from app.services import ownership_transition

    google = FakeGoogleBusinessProfileClient(google_user_id=f"g-xfer-{uuid.uuid4().hex[:8]}")
    w = await _previous_owner_with_everything(db_session, google)

    async def broken(*args, **kwargs):
        raise RuntimeError("simulated failure half way through")

    a, account_id, reply_id, series_id = w["a"], w["account_id"], w["reply"].id, w["series"].id
    monkeypatch.setattr(ownership_transition, "withdraw_auto_approvals", broken)
    service = _oauth(db_session, google)
    state = (await service.create_connect_request(user_id=uuid.uuid4())).split("state=")[1]
    await db_session.commit()
    with pytest.raises(RuntimeError):
        await service.handle_callback(code="auth-code", state=state)
    await db_session.rollback()

    account = await _fresh(db_session, GmbAccount, account_id)
    assert account.user_id == a and account.connected is False  # the transfer didn't happen...
    assert (await _fresh(db_session, GmbReplyAutomationConsent, reply_id)).revoked_at is None  # ...nor half of it
    assert (await _fresh(db_session, GmbPostSeries, series_id)).status == "ACTIVE"


async def test_a_consent_left_by_a_previous_owner_is_ignored_and_the_new_owner_can_grant(db_session):
    """Rows from before the fix: the transfer happened without the clean-up, so A's consent is still unrevoked."""
    google = FakeGoogleBusinessProfileClient(google_user_id=f"g-xfer-{uuid.uuid4().hex[:8]}")
    a, b = uuid.uuid4(), uuid.uuid4()
    location = await _enabled_location(db_session, a, client=google)
    now = utcnow()
    leftover = await GmbReplyAutomationConsentRepository(db_session).create(
        gmb_location_id=location.id, granted_by_user_id=a, mode="AUTO_4_5", min_rating=4,
        consent_text_version=CONSENT_TEXT_VERSION, effective_from=now, granted_at=now)
    leftover_post = await GmbPostAutomationConsentRepository(db_session).create(
        gmb_location_id=location.id, granted_by_user_id=a, consent_text_version=POST_CONSENT_TEXT_VERSION, granted_at=now)
    await db_session.execute(update(GmbAccount).where(GmbAccount.id == location.gmb_account_id).values(user_id=b))
    await db_session.commit()

    db = db_session
    assert await GmbReplyAutomationConsentRepository(db).get_active(location.id, now=utcnow()) is None
    assert await GmbPostAutomationConsentRepository(db).get_current(location.id, by_owner=True) is None
    reply_service = GmbReplyConsentService(location_repo=GmbLocationRepository(db),
                                           settings_repo=AutomationSettingsRepository(db),
                                           consent_repo=GmbReplyAutomationConsentRepository(db))
    assert await reply_service.get_current(user_id=b, location_id=location.id) is None

    granted = await reply_service.grant(user_id=b, location_id=location.id, consent_text_version=CONSENT_TEXT_VERSION)
    assert granted.granted_by_user_id == b
    old = await _fresh(db, GmbReplyAutomationConsent, leftover.id)
    assert old.revoked_at is not None and old.revoked_by_user_id == b
    assert (await GmbReplyAutomationConsentRepository(db).get_active(location.id, now=utcnow())).id == granted.id

    post_service = PostAutomationService(db=db, settings=get_settings(), location_repo=GmbLocationRepository(db),
                                            settings_repo=AutomationSettingsRepository(db),
                                            consent_repo=GmbPostAutomationConsentRepository(db))
    await post_service.grant(user_id=b, location_id=location.id, consent_text_version=POST_CONSENT_TEXT_VERSION)
    assert (await _fresh(db, GmbPostAutomationConsent, leftover_post.id)).revoked_at is not None
    assert (await GmbPostAutomationConsentRepository(db).get_current(location.id, by_owner=True)).granted_by_user_id == b


# ----------------------------------------------------------------------------- work already claimed by a worker
async def test_a_photo_of_the_previous_owner_is_never_sent(db_session):
    google, bucket = FakeGoogleBusinessProfileClient(), FakeMinio()
    a = uuid.uuid4()
    location = await _enabled_location(db_session, a, client=google)
    photo = await _photo(db_session, location, a, bucket=bucket)
    await db_session.execute(update(GmbAccount).where(GmbAccount.id == location.gmb_account_id).values(user_id=uuid.uuid4()))
    await db_session.commit()
    token = await GmbLocationPhotoRepository(db_session).claim(photo.id)
    await db_session.commit()
    publisher = location_photo_worker.build_publisher(
        db_session, settings_with(gmb_location_photos_enabled=True), google=google,
        store=LocationPhotoStore(get_settings(), storage=bucket))
    assert await publisher.run(photo.id, token) == "failed"
    row = await _fresh(db_session, GmbLocationPhoto, photo.id)
    assert (row.status, row.failure_reason) == ("FAILED", "OWNERSHIP_CHANGED") and google.media_call_log == []


async def test_an_owner_change_during_the_byte_upload_stops_before_the_create(db_session):
    google, bucket = FakeGoogleBusinessProfileClient(), FakeMinio()
    a = uuid.uuid4()
    location = await _enabled_location(db_session, a, client=google)
    photo = await _photo(db_session, location, a, bucket=bucket)
    await db_session.commit()
    real_upload = google.upload_media_bytes

    async def upload_then_transfer(**kwargs):
        result = await real_upload(**kwargs)
        await db_session.execute(update(GmbAccount).where(GmbAccount.id == location.gmb_account_id)
                                 .values(user_id=uuid.uuid4()))
        return result

    google.upload_media_bytes = upload_then_transfer
    token = await GmbLocationPhotoRepository(db_session).claim(photo.id)
    await db_session.commit()
    publisher = location_photo_worker.build_publisher(
        db_session, settings_with(gmb_location_photos_enabled=True), google=google,
        store=LocationPhotoStore(get_settings(), storage=bucket))
    assert await publisher.run(photo.id, token) == "failed"
    row = await _fresh(db_session, GmbLocationPhoto, photo.id)
    assert row.failure_reason == "OWNERSHIP_CHANGED" and row.google_create_started_at is None
    assert "create_location_media" not in [m for m, _ in google.media_call_log]


async def test_a_claimed_schedule_of_the_previous_owner_fails_without_calling_google(db_session):
    client = FakeGoogleBusinessProfileClient()
    seeded = await seed_post(db_session)
    row = await insert_schedule(db_session, seeded, minutes_ago=1)
    await db_session.execute(update(GmbAccount).where(GmbAccount.id == seeded.account_id).values(user_id=uuid.uuid4()))
    svc = schedule_graph(db_session, client=client)
    assert await svc.run_due(row.id) == "failed"
    sched = await _fresh(db_session, GmbPostSchedule, row.id)
    assert (sched.status, sched.failure_reason) == ("FAILED", "OWNERSHIP_CHANGED")
    assert client.create_local_post_calls == 0

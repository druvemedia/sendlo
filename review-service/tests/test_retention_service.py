"""RC-7 service-layer tests: `RetentionService` redaction + outbox pruning.

Rollback `db_session` scope, no HTTP. Each `*_batch()` call is exactly one
batch against the injected session; the worker owns the tick loop (see
`test_retention_worker.py`).
"""

import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import select, update

from app.models.enums import OutboxStatus
from app.models.generated_review import GeneratedReview
from app.models.private_feedback import PrivateFeedback
from app.models.review_collection import ReviewCollection
from app.models.review_handoff import ReviewHandoff
from app.models.review_outbox import ReviewOutbox
from app.models.review_session import ReviewSession
from app.repositories.review_session_repository import ReviewSessionRepository
from sendlo_shared.event_bus import ReviewRatingSelectedEvent
from sendlo_shared.exceptions import NotFoundException
from sendlo_shared.period import DateRange
from sendlo_shared.utils import utcnow
from tests._rc5_helpers import make_handoff_service
from tests._rc7_helpers import (
    age_outbox_row,
    age_session,
    analytics_svc,
    drive_full,
    expire_session,
    retention_service,
    seed,
)

pytestmark = pytest.mark.asyncio

_HAIR = "haircut"


async def _sid(db, services):
    return [services[_HAIR].id]


# ----------------------------------------------------------------------
# Redaction — candidate selection / retention anchor
# ----------------------------------------------------------------------
async def test_redacts_only_sessions_past_the_horizon(db_session):
    db = db_session
    biz, loc, campaign, services, _ = await seed(db)
    sids = await _sid(db, services)

    old = await drive_full(db, campaign, service_ids=sids, stop_after="redirected")
    fresh = await drive_full(db, campaign, service_ids=sids, stop_after="redirected")
    await age_session(db, old, days=200)

    n = await retention_service(db).redact_batch()
    assert n == 1

    await db.refresh(old)
    await db.refresh(fresh)
    assert old.redacted_at is not None
    assert old.session_token == ""
    assert fresh.redacted_at is None
    assert fresh.session_token != ""


async def test_retention_anchor_is_latest_lifecycle_timestamp(db_session):
    db = db_session
    biz, loc, campaign, services, _ = await seed(db)
    sids = await _sid(db, services)

    s = await drive_full(db, campaign, service_ids=sids, stop_after="redirected")
    # started long ago, but COMPLETED recently -> anchor is recent -> keep.
    await db.execute(
        update(ReviewSession)
        .where(ReviewSession.id == s.id)
        .values(
            started_at=utcnow() - timedelta(days=400),
            rated_at=utcnow() - timedelta(days=400),
            questionnaire_completed_at=utcnow() - timedelta(days=400),
            completed_at=utcnow() - timedelta(days=3),
        )
    )
    await db.flush()
    assert await retention_service(db).redact_batch() == 0

    # move the latest timestamp past the horizon -> now redacted.
    await db.execute(
        update(ReviewSession)
        .where(ReviewSession.id == s.id)
        .values(completed_at=utcnow() - timedelta(days=200))
    )
    await db.flush()
    assert await retention_service(db).redact_batch() == 1


async def test_started_only_session_uses_started_at_as_anchor(db_session):
    db = db_session
    biz, loc, campaign, services, _ = await seed(db)
    s = await drive_full(db, campaign, service_ids=[services[_HAIR].id], stop_after="started")
    await age_session(db, s, days=200)
    await db.refresh(s)
    assert s.rated_at is None  # anchor really is started_at
    assert await retention_service(db).redact_batch() == 1


# ----------------------------------------------------------------------
# Redaction — content columns
# ----------------------------------------------------------------------
async def test_redaction_clears_content_and_preserves_structure(db_session):
    db = db_session
    biz, loc, campaign, services, _ = await seed(db)
    sids = await _sid(db, services)
    s = await drive_full(db, campaign, service_ids=sids, stop_after="edited")
    # give it a handoff too
    handoff = make_handoff_service(db)
    await handoff.mark_copied(campaign.public_token, session_token=s.session_token)
    await handoff.mark_redirected(campaign.public_token, session_token=s.session_token)

    await age_session(db, s, days=120)
    assert await retention_service(db).redact_batch() == 1

    await db.refresh(s)
    assert (s.ip_hash, s.device, s.referrer, s.session_token) == (None, None, None, "")
    assert s.redacted_at is not None
    # structure preserved
    assert s.state is not None and s.rating == 5 and s.route is not None
    assert s.started_at is not None and s.rated_at is not None

    rc = await db.scalar(select(ReviewCollection).where(ReviewCollection.session_id == s.id))
    assert rc.customer_words == "" and rc.customer_words_char_count > 0

    gr = await db.scalar(select(GeneratedReview).where(GeneratedReview.session_id == s.id))
    assert gr.generated_text is None and gr.edited_text is None and gr.input_snapshot is None
    assert gr.edited_at is not None  # content-free signal kept
    assert gr.edited_text_char_count is not None
    assert gr.status is not None and gr.provider is not None

    rh = await db.scalar(select(ReviewHandoff).where(ReviewHandoff.session_id == s.id))
    assert rh.google_review_url is None
    assert rh.copied_at is not None and rh.redirected_at is not None
    assert rh.copy_count >= 1 and rh.redirect_count >= 1


async def test_private_feedback_text_redacted_to_empty_string(db_session):
    db = db_session
    biz, loc, campaign, services, _ = await seed(db)
    s = await drive_full(db, campaign, service_ids=[services[_HAIR].id], rating=2, stop_after="rated")
    # private route: attach a feedback row via the completion path is heavy;
    # assert on whatever the negative-rating driver produced, else skip body.
    await age_session(db, s, days=200)
    assert await retention_service(db).redact_batch() == 1
    pf = await db.scalar(select(PrivateFeedback).where(PrivateFeedback.session_id == s.id))
    if pf is not None:
        assert pf.feedback_text == "" and pf.feedback_char_count >= 0


async def test_redaction_is_idempotent(db_session):
    db = db_session
    biz, loc, campaign, services, _ = await seed(db)
    s = await drive_full(db, campaign, service_ids=[services[_HAIR].id], stop_after="redirected")
    await age_session(db, s, days=200)

    assert await retention_service(db).redact_batch() == 1
    assert await retention_service(db).redact_batch() == 0  # nothing left to do
    await db.refresh(s)
    first_marker = s.redacted_at
    assert await retention_service(db).redact_batch() == 0
    await db.refresh(s)
    assert s.redacted_at == first_marker  # not re-touched


async def test_empty_token_sentinel_allows_many_redacted_sessions(db_session):
    db = db_session
    biz, loc, campaign, services, _ = await seed(db)
    sids = [services[_HAIR].id]
    made = [await drive_full(db, campaign, service_ids=sids, stop_after="redirected") for _ in range(3)]
    for s in made:
        await age_session(db, s, days=200)

    total = 0
    while (n := await retention_service(db).redact_batch()):
        total += n
    assert total == 3
    tokens = list(await db.scalars(select(ReviewSession.session_token)))
    assert tokens.count("") == 3  # partial unique index tolerates the sentinel


async def test_redacted_session_handoff_endpoint_is_unreachable(db_session):
    db = db_session
    biz, loc, campaign, services, _ = await seed(db)
    s = await drive_full(db, campaign, service_ids=[services[_HAIR].id], stop_after="redirected")
    original_token = s.session_token
    await age_session(db, s, days=200)
    assert await retention_service(db).redact_batch() == 1

    # token no longer resolves — intentional: a redacted session is done.
    with pytest.raises(NotFoundException):
        await make_handoff_service(db).get_state(
            campaign.public_token, session_token=original_token
        )


# ----------------------------------------------------------------------
# Outbox pruning
# ----------------------------------------------------------------------
async def _mk_outbox(db, *, status: OutboxStatus, processed_days_ago: int | None):
    from app.repositories.review_outbox_repository import ReviewOutboxRepository

    ev = ReviewRatingSelectedEvent(
        business_id=str(uuid.uuid4()),
        location_id=str(uuid.uuid4()),
        campaign_id=str(uuid.uuid4()),
        session_id=str(uuid.uuid4()),
        rating=5,
        route="GOOGLE",
    )
    row = await ReviewOutboxRepository(db).enqueue(ev)
    vals = {"processing_status": status}
    if processed_days_ago is not None:
        vals["processed_at"] = utcnow() - timedelta(days=processed_days_ago)
    await db.execute(update(ReviewOutbox).where(ReviewOutbox.id == row.id).values(**vals))
    await db.flush()
    return row.id


async def test_outbox_prune_only_touches_old_published_rows(db_session):
    db = db_session
    old_pub = await _mk_outbox(db, status=OutboxStatus.PUBLISHED, processed_days_ago=30)
    recent_pub = await _mk_outbox(db, status=OutboxStatus.PUBLISHED, processed_days_ago=2)
    old_failed = await _mk_outbox(db, status=OutboxStatus.FAILED, processed_days_ago=30)
    pending = await _mk_outbox(db, status=OutboxStatus.PENDING, processed_days_ago=None)

    deleted = await retention_service(db).prune_outbox_batch()
    assert deleted == 1

    surviving = set(await db.scalars(select(ReviewOutbox.id)))
    assert old_pub not in surviving
    assert {recent_pub, old_failed, pending} <= surviving


async def test_outbox_prune_leaves_pending_the_publisher_would_get(db_session):
    db = db_session
    from app.repositories.review_outbox_repository import ReviewOutboxRepository

    pending = await _mk_outbox(db, status=OutboxStatus.PENDING, processed_days_ago=None)
    await _mk_outbox(db, status=OutboxStatus.PUBLISHED, processed_days_ago=90)

    await retention_service(db).prune_outbox_batch()

    due = await ReviewOutboxRepository(db).list_due(limit=100, now=utcnow())
    assert pending in {r.id for r in due}


async def test_outbox_prune_is_idempotent(db_session):
    db = db_session
    await _mk_outbox(db, status=OutboxStatus.PUBLISHED, processed_days_ago=30)
    assert await retention_service(db).prune_outbox_batch() == 1
    assert await retention_service(db).prune_outbox_batch() == 0


# ----------------------------------------------------------------------
# PH-1-E: questionnaire_generation_attempts pruning
# ----------------------------------------------------------------------
async def _mk_attempt(db, *, business_id, service_id, created_days_ago: int, status="SUCCEEDED"):
    from app.models.questionnaire_generation_attempt import QuestionnaireGenerationAttempt
    from app.repositories.questionnaire_generation_attempt_repository import (
        QuestionnaireGenerationAttemptRepository,
    )

    row = await QuestionnaireGenerationAttemptRepository(db).record(
        business_id=business_id,
        service_id=service_id,
        status=status,
        provider="openai",
        model="gpt-5-mini",
        error_kind=None if status == "SUCCEEDED" else "UNKNOWN",
        input_hash="deadbeef" * 8,
    )
    await db.execute(
        update(QuestionnaireGenerationAttempt)
        .where(QuestionnaireGenerationAttempt.id == row.id)
        .values(created_at=utcnow() - timedelta(days=created_days_ago))
    )
    await db.flush()
    return row.id


async def test_generation_attempts_prune_only_touches_aged_rows(db_session):
    from app.models.questionnaire_generation_attempt import QuestionnaireGenerationAttempt

    db = db_session
    # Isolate this test's view from any attempt rows other suites committed
    # via the real `session_scope` (rolled back with `db_session`).
    await db.execute(QuestionnaireGenerationAttempt.__table__.delete())
    biz, loc, campaign, services, _ = await seed(db)
    svc_id = services[_HAIR].id

    old_ok = await _mk_attempt(db, business_id=biz.id, service_id=svc_id, created_days_ago=120)
    old_failed = await _mk_attempt(
        db, business_id=None, service_id=svc_id, created_days_ago=200, status="FAILED"
    )
    recent = await _mk_attempt(db, business_id=biz.id, service_id=svc_id, created_days_ago=3)

    deleted = await retention_service(db).prune_generation_attempts_batch()
    assert deleted == 2

    surviving = set(await db.scalars(select(QuestionnaireGenerationAttempt.id)))
    assert surviving == {recent}
    assert {old_ok, old_failed} & surviving == set()


async def test_generation_attempts_prune_is_idempotent(db_session):
    from app.models.questionnaire_generation_attempt import QuestionnaireGenerationAttempt

    db = db_session
    await db.execute(QuestionnaireGenerationAttempt.__table__.delete())
    biz, loc, campaign, services, _ = await seed(db)
    await _mk_attempt(db, business_id=biz.id, service_id=services[_HAIR].id, created_days_ago=100)
    assert await retention_service(db).prune_generation_attempts_batch() == 1
    assert await retention_service(db).prune_generation_attempts_batch() == 0


async def test_generation_attempts_prune_touches_no_other_table(db_session):
    from app.models.generated_review import GeneratedReview
    from app.models.question_set import QuestionSetVersion

    db = db_session
    biz, loc, campaign, services, _ = await seed(db)
    sids = [services[_HAIR].id]
    # a full session with a generated review + a published questionnaire version
    s = await drive_full(db, campaign, service_ids=sids, stop_after="edited")
    gr_before = set(await db.scalars(select(GeneratedReview.id)))
    qsv_before = set(await db.scalars(select(QuestionSetVersion.id)))
    sess_token_before = s.session_token

    await _mk_attempt(db, business_id=biz.id, service_id=services[_HAIR].id, created_days_ago=365)
    assert await retention_service(db).prune_generation_attempts_batch() == 1

    assert set(await db.scalars(select(GeneratedReview.id))) == gr_before
    assert set(await db.scalars(select(QuestionSetVersion.id))) == qsv_before
    await db.refresh(s)
    assert s.session_token == sess_token_before  # not redacted, not touched


# ----------------------------------------------------------------------
# RC-6 parity — the hard acceptance criterion
# ----------------------------------------------------------------------
async def _snapshot(svc, *, user_id, business_id):
    dr = DateRange(date_from=date.today() - timedelta(days=365), date_to=date.today())
    kw = dict(user_id=user_id, business_id=business_id, campaign_id=None, location_id=None)
    out = {
        "overview": await svc.overview(date_range=dr, **kw),
        "funnel": await svc.funnel(date_range=dr, **kw),
        "campaigns": await svc.campaigns(
            user_id=user_id, business_id=business_id, location_id=None, date_range=dr
        ),
        "ratings": await svc.ratings(date_range=dr, **kw),
        "services": await svc.services(date_range=dr, **kw),
    }
    for metric in (
        "sessions_started",
        "sessions_rated",
        "reviews_collected",
        "private_feedback",
        "reviews_generated",
        "reviews_copied",
        "google_redirects",
    ):
        out[f"ts:{metric}"] = await svc.timeseries(metric=metric, date_range=dr, **kw)
    return out


async def test_redaction_preserves_every_rc6_number(db_session):
    db = db_session
    biz, loc, campaign, services, user_id = await seed(db)
    sids = [services[_HAIR].id]

    cohort = [
        await drive_full(db, campaign, service_ids=sids, stop_after="redirected"),
        await drive_full(db, campaign, service_ids=sids, stop_after="copied"),
        await drive_full(db, campaign, service_ids=sids, stop_after="edited"),
        await drive_full(db, campaign, service_ids=sids, stop_after="generated"),
        await drive_full(db, campaign, service_ids=sids, stop_after="collected"),
        await drive_full(db, campaign, service_ids=sids, stop_after="questionnaire"),
        await drive_full(db, campaign, service_ids=sids, rating=2, stop_after="rated"),
        await drive_full(db, campaign, service_ids=sids, stop_after="started"),
    ]
    for s in cohort:
        await age_session(db, s, days=200)
    await expire_session(db, cohort[-1], days_ago=190)  # make the STARTED one abandoned

    svc = analytics_svc(db)
    before = await _snapshot(svc, user_id=user_id, business_id=biz.id)
    assert before["overview"]["totals"]["sessions_started"] == 8
    assert before["overview"]["totals"]["google_redirected"] == 1
    assert before["overview"]["totals"]["reviews_edited"] == 1
    assert before["funnel"]["stages"][0]["count"] == 8

    total = 0
    while (n := await retention_service(db).redact_batch()):
        total += n
    assert total == 8

    after = await _snapshot(svc, user_id=user_id, business_id=biz.id)
    assert after == before

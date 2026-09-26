"""Scanner eligibility query: a review whose AUTOMATION attempt cap is used up
must be excluded IN the query — selecting it only to have `automate_review`
reject it (`MAX_ATTEMPTS_EXCEEDED`) re-selected the same row on every pass
(a production hot loop) and let exhausted reviews starve newer ones behind
the per-location `LIMIT`. Rollback `db_session`, real migrated schema.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest

from app.core.config import get_settings
from app.models.enums import GmbReplyGenerationStatus
from app.repositories.gmb_reply_generation_attempt_repository import (
    GmbReplyGenerationAttemptRepository,
)
from app.repositories.gmb_review_repository import GmbReviewRepository
from app.services.google_client import GooglePermissionDeniedError
from sendlo_shared.utils import utcnow
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.test_gmb_reply_automation import _consented_location, _happy_path, _seed_review

pytestmark = pytest.mark.asyncio

_CAP = get_settings().gmb_reply_automation_max_attempts_per_review


async def _ids(db, location_id, *, cap=_CAP, limit=10):
    rows = await GmbReviewRepository(db).list_eligible_for_automation(
        location_id, now=utcnow(), limit=limit, max_automation_attempts=cap
    )
    return [r.id for r in rows]


async def _add_failed_automation_attempts(db, review, location, n: int) -> None:
    attempts = GmbReplyGenerationAttemptRepository(db)
    for _ in range(n):
        await attempts.create(
            gmb_review_id=review.id,
            gmb_location_id=location.id,
            attempt=await attempts.next_attempt(review.id),
            status=GmbReplyGenerationStatus.FAILED,
            origin="AUTOMATION",
            hold_reason="GENERATION_FAILED",
            error_kind="TIMEOUT",
            failed_at=utcnow(),
        )


async def test_review_at_the_automation_cap_is_excluded_by_the_query(db_session):
    """Real path: each cycle's GET fails (403) -> PUBLISH_FAILED -> retried with a fresh
    attempt, until the cap is reached; from then on the query must not return it."""
    service, location, review, client = await _happy_path(db_session, uuid.uuid4())
    client.get_review_queue[review.google_review_resource] = [GooglePermissionDeniedError("denied")] * (_CAP + 2)

    for used in range(1, _CAP + 1):
        assert review.id in await _ids(db_session, location.id)  # still under the cap: retryable
        result = await service.automate_review(review_id=review.id, location_id=location.id)
        assert result["hold_reason"] == "PUBLISH_FAILED"
        assert await GmbReplyGenerationAttemptRepository(db_session).count_for_review(review.id) == used

    assert review.id not in await _ids(db_session, location.id)  # 23: exhausted -> not a candidate
    # The old (uncapped) behaviour is still what any caller that omits the cap gets.
    legacy = await GmbReviewRepository(db_session).list_eligible_for_automation(
        location.id, now=utcnow(), limit=10
    )
    assert review.id in [r.id for r in legacy]


async def test_failed_generation_attempts_count_toward_the_cap_too(db_session):
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, uuid.uuid4(), client=client)
    review = await _seed_review(db_session, location)

    await _add_failed_automation_attempts(db_session, review, location, _CAP - 1)
    assert review.id in await _ids(db_session, location.id)
    await _add_failed_automation_attempts(db_session, review, location, 1)
    assert review.id not in await _ids(db_session, location.id)


async def test_the_cap_applies_to_the_1_to_3_star_suggestion_band_too(db_session):
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, uuid.uuid4(), client=client)
    review = await _seed_review(db_session, location, star_rating=2)

    await _add_failed_automation_attempts(db_session, review, location, _CAP)

    assert review.id not in await _ids(db_session, location.id)


async def test_an_exhausted_review_does_not_starve_a_newer_eligible_one(db_session):
    """Oldest-first + `LIMIT`: before the fix, an exhausted review kept the only slot."""
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, uuid.uuid4(), client=client)
    now = utcnow()
    old = await _seed_review(db_session, location, google_review_id="rev-old", google_create_time=now - timedelta(days=5))
    new = await _seed_review(db_session, location, google_review_id="rev-new", google_create_time=now)
    await _add_failed_automation_attempts(db_session, old, location, _CAP)

    capped = await _ids(db_session, location.id, limit=1)
    legacy = [r.id for r in await GmbReviewRepository(db_session).list_eligible_for_automation(
        location.id, now=utcnow(), limit=1)]

    assert capped == [new.id]  # 28
    assert legacy == [old.id]  # documents the bug the cap filter fixes


async def test_a_normal_eligible_review_is_still_selected(db_session):
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, uuid.uuid4(), client=client)
    review = await _seed_review(db_session, location)

    assert await _ids(db_session, location.id) == [review.id]  # 27


# ----------------------------------------------------------------------
# Terminal / recoverable states, enforced by the QUERY itself (rows seeded
# directly — no service, no lock, no automation orchestration involved).
# ----------------------------------------------------------------------
_H_READ = "GOOGLE_REVIEW_READ_NOT_FOUND"
_H_REPLY = "GOOGLE_REVIEW_REPLY_NOT_FOUND"
_H_RETRY_1 = "GOOGLE_REVIEW_REPLY_NOT_FOUND_RETRY_1"
_H_RETRY_2 = "GOOGLE_REVIEW_REPLY_NOT_FOUND_RETRY_2"
_H_PERSISTENT = "GOOGLE_REVIEW_NOT_FOUND_PERSISTENT"


async def _seed_current_attempt(
    db, review, location, *, workflow_status, hold_reason, approved_by="AUTOMATION_RULE",
    publish_attempted_after_sync: bool = True, extra_capped_attempts: int = 0,
):
    attempts = GmbReplyGenerationAttemptRepository(db)
    for _ in range(extra_capped_attempts):
        await _add_failed_automation_attempts(db, review, location, 1)
    published_at = review.last_synced_at + timedelta(seconds=30 if publish_attempted_after_sync else -30)
    row = await attempts.create(
        gmb_review_id=review.id,
        gmb_location_id=location.id,
        attempt=await attempts.next_attempt(review.id),
        status=GmbReplyGenerationStatus.SUCCEEDED,
        workflow_status=workflow_status,
        origin="AUTOMATION",
        generated_text="Thanks a lot!",
        approved_text="Thanks a lot!",
        approved_by=approved_by,
        hold_reason=hold_reason,
        publish_attempted_at=published_at,
        succeeded_at=utcnow(),
    )
    await attempts.set_current(review.id, row)
    return row


@pytest.mark.parametrize(
    ("case", "kwargs", "star", "expected"),
    [
        ("persistent 404 is never a candidate", dict(workflow_status="PUBLISH_FAILED", hold_reason=_H_PERSISTENT, publish_attempted_after_sync=False), 5, False),
        ("READ hold, no later sync yet", dict(workflow_status="PUBLISH_FAILED", hold_reason=_H_READ, publish_attempted_after_sync=True), 5, False),
        ("REPLY hold, no later sync yet", dict(workflow_status="PUBLISH_FAILED", hold_reason=_H_REPLY, publish_attempted_after_sync=True), 5, False),
        ("READ hold, a later sync returned the review", dict(workflow_status="PUBLISH_FAILED", hold_reason=_H_READ, publish_attempted_after_sync=False), 5, True),
        ("REPLY hold, a later sync returned the review", dict(workflow_status="PUBLISH_FAILED", hold_reason=_H_REPLY, publish_attempted_after_sync=False), 5, True),
        ("RETRY_1 rung, recovery not due (no later sync)", dict(workflow_status="PUBLISH_FAILED", hold_reason=_H_RETRY_1, publish_attempted_after_sync=True), 5, False),
        ("RETRY_1 rung, a later sync returned the review", dict(workflow_status="PUBLISH_FAILED", hold_reason=_H_RETRY_1, publish_attempted_after_sync=False), 5, True),
        ("RETRY_2 rung, recovery not due (no later sync)", dict(workflow_status="PUBLISH_FAILED", hold_reason=_H_RETRY_2, publish_attempted_after_sync=True), 5, False),
        ("RETRY_2 rung, a later sync returned the review", dict(workflow_status="PUBLISH_FAILED", hold_reason=_H_RETRY_2, publish_attempted_after_sync=False), 5, True),
        ("recoverable hold left APPROVED by a crashed recovery", dict(workflow_status="APPROVED", hold_reason=_H_READ, publish_attempted_after_sync=False), 4, True),
        ("owner-approved text is never auto-published", dict(workflow_status="PUBLISH_FAILED", hold_reason=_H_READ, approved_by="OWNER", publish_attempted_after_sync=False), 5, False),
        ("404 hold on a 1-3 star review is never recoverable", dict(workflow_status="PUBLISH_FAILED", hold_reason=_H_READ, publish_attempted_after_sync=False), 3, False),
        ("404 hold not in a publish-retry state", dict(workflow_status="GENERATED", hold_reason=_H_READ, publish_attempted_after_sync=False), 5, False),
        ("already PUBLISHED", dict(workflow_status="PUBLISHED", hold_reason=None), 5, False),
        ("already CONFLICT", dict(workflow_status="CONFLICT", hold_reason="GOOGLE_REPLY_EXISTS"), 5, False),
        ("ordinary publish failure is still a (capped) retry candidate", dict(workflow_status="PUBLISH_FAILED", hold_reason="PUBLISH_FAILED"), 5, True),
    ],
)
async def test_query_level_eligibility_for_review_404_and_terminal_states(db_session, case, kwargs, star, expected):
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, uuid.uuid4(), client=client)
    review = await _seed_review(db_session, location, star_rating=star)
    await _seed_current_attempt(db_session, review, location, **kwargs)

    assert (review.id in await _ids(db_session, location.id)) is expected, case


async def test_a_recoverable_404_hold_is_selected_even_when_the_cap_is_used_up(db_session):
    """Recovery re-publishes the SAME attempt: it creates no attempt, so the cap must not block it."""
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, uuid.uuid4(), client=client)
    review = await _seed_review(db_session, location)
    await _seed_current_attempt(
        db_session, review, location, workflow_status="PUBLISH_FAILED", hold_reason=_H_READ,
        publish_attempted_after_sync=False, extra_capped_attempts=_CAP,
    )

    assert review.id in await _ids(db_session, location.id)


async def test_a_recoverable_404_hold_is_still_selected_when_a_sync_recorded_a_google_reply(db_session):
    """New work is skipped once Google has a reply (GMB-9K) — but a recovery rung is different: the
    synced reply may be Sendlo's OWN reply that landed despite the 404, and only the recovery run's
    fresh GET can reconcile it (exact match -> PUBLISHED, other reply -> conflict). It never writes
    blindly and never creates an attempt."""
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, uuid.uuid4(), client=client)
    review = await _seed_review(db_session, location, google_reply_comment="Replied directly on Google")
    await _seed_current_attempt(
        db_session, review, location, workflow_status="PUBLISH_FAILED", hold_reason=_H_READ,
        publish_attempted_after_sync=False,
    )

    assert review.id in await _ids(db_session, location.id)


async def test_a_synced_google_reply_still_excludes_ordinary_new_work(db_session):
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, uuid.uuid4(), client=client)
    review = await _seed_review(db_session, location, google_reply_comment="Replied directly on Google")
    await _seed_current_attempt(
        db_session, review, location, workflow_status="PUBLISH_FAILED", hold_reason="PUBLISH_FAILED",
    )

    assert review.id not in await _ids(db_session, location.id)

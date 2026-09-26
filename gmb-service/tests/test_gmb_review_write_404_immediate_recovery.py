"""Immediate recovery of `reviews.get` = 200 -> `reviews.updateReply` = 404.

A write 404 no longer waits for the next review sync: inside the lock the caller
already holds, the service pauses briefly, re-reads the review (current canonical
resource), decides from the reply Google then shows, and re-sends the SAME approved
text at most once. Only if that also fails does the attempt fall back to the
sync-driven ladder. Never an AI call, never a new attempt row, never a second write
when the reply already landed.

Rollback `db_session`, real migrated schema, real Redis for the lock tests.
The pause itself is replaced by the recorder in `conftest.recovery_backoffs`.
"""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from app.core.config import get_settings
from app.models.enums import GmbReviewNotFoundHold
from app.models.gmb_review import GmbReview
from app.services.gmb_reply_generation_service import (
    GmbReplyGenerationService,
    GoogleReviewUnavailableException,
)
from app.services.google_client import (
    GoogleAuthExpiredError,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleReviewReadNotFoundError,
    GoogleReviewReplyNotFoundError,
)
from sendlo_shared.exceptions import ConflictException, ExternalServiceException
from sendlo_shared.redis import RedisClient
from sendlo_shared.utils import utcnow
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.test_gmb_reply_automation import _DEFAULT_TEXT, _current, _happy_path
from tests.test_gmb_reply_publishing_service import _approved_review
from tests.test_gmb_review_404_publish import _attempt_count, _eligible, _legacy_publish_failed_row, _raw, _sync

pytestmark = pytest.mark.asyncio

_ORIGINAL_BACKOFF = GmbReplyGenerationService._recovery_backoff  # captured before the conftest recorder patches it
REPLY = GmbReviewNotFoundHold.REPLY.value
REJECTED = GmbReviewNotFoundHold.REJECTED.value
_NF = GoogleReviewReplyNotFoundError


def _reply(comment: str, state: str | None = "APPROVED", **extra) -> dict:
    reply = {"comment": comment, **extra}
    if state is not None:
        reply["reviewReplyState"] = state
    return reply


async def _automated(db_session, *, write_errors, reads=None):
    """A 4-5★ automation attempt whose first `updateReply` calls raise `write_errors`; `reads` (a list)
    scripts the successive `reviews.get` responses (the first is the pre-publish read)."""
    client = FakeGoogleBusinessProfileClient()
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), client=client)
    res = review.google_review_resource
    client.update_review_reply_queue[res] = list(write_errors)
    location.next_review_sync_at = utcnow() + timedelta(hours=1)  # as in production, right after a sync
    if reads is not None:
        client.get_review_queue[res] = [r if isinstance(r, Exception) else {"name": res, **r} for r in reads]
    result = await service.automate_review(review_id=review.id, location_id=location.id)
    return service, location, review, client, result


async def _one_generation_one_attempt(db_session, service, review):
    assert service._generator.calls == 1  # ONE AI generation per approved attempt, ever
    assert await _attempt_count(db_session, review.id) == 1


# ----------------------------------------------------------------------
# Immediate recovery: short pause -> re-read -> same reply
# ----------------------------------------------------------------------
async def test_a_write_404_recovers_immediately_with_one_bounded_backoff_and_the_same_reply(db_session, recovery_backoffs):
    service, location, review, client, result = await _automated(db_session, write_errors=[_NF("nf")])

    assert result["reply"]["workflow_status"] == "PUBLISHED"
    assert recovery_backoffs == [get_settings().gmb_reply_write_404_recovery_delay_seconds]  # one short pause
    assert 0 < recovery_backoffs[0] <= 15
    assert client.get_review_calls == 2  # the pre-publish read AND the second GET before the retry
    assert client.update_review_reply_calls == 2  # the 404 write + exactly one retry
    assert [c[1] for c in client.update_review_reply_call_log] == [_DEFAULT_TEXT, _DEFAULT_TEXT]  # SAME text
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "PUBLISHED" and attempt.hold_reason is None
    assert attempt.published_text == _DEFAULT_TEXT and attempt.approved_by == "AUTOMATION_RULE"
    await _one_generation_one_attempt(db_session, service, review)  # 4, 5


async def test_the_pause_is_a_real_bounded_sleep_when_not_replaced(monkeypatch):
    import app.services.gmb_reply_generation_service as module

    slept: list[float] = []

    async def _sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(module.asyncio, "sleep", _sleep)
    await _ORIGINAL_BACKOFF(object(), 3.0)
    await _ORIGINAL_BACKOFF(object(), 0)
    assert slept == [3.0]  # a zero delay never sleeps; the configured delay is bounded to 15s (Settings.le)


async def test_the_pause_and_recovery_run_inside_the_lock_so_two_workers_cannot_both_recover(db_session, monkeypatch):
    client = FakeGoogleBusinessProfileClient()
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), client=client)
    client.update_review_reply_queue[review.google_review_resource] = [_NF("nf")]
    other_worker = RedisClient(get_settings().redis_url)
    observed: list[bool] = []

    async def _probe(self, seconds):  # noqa: ARG001 - runs while worker A is mid-recovery
        got = await other_worker.acquire_idempotency_lock(f"gmb-reply-gen:{review.id}", ttl_seconds=5)
        observed.append(got)

    monkeypatch.setattr(GmbReplyGenerationService, "_recovery_backoff", _probe)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert observed == [False]  # worker B could NOT take the lock during A's recovery
    assert result["reply"]["workflow_status"] == "PUBLISHED"
    await other_worker.close()


async def test_a_second_worker_cannot_start_a_recovery_while_the_attempt_is_locked(db_session):
    client = FakeGoogleBusinessProfileClient()
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), client=client)
    client.update_review_reply_queue[review.google_review_resource] = [_NF("nf")] * 2
    worker_a = RedisClient(get_settings().redis_url)
    assert await worker_a.acquire_idempotency_lock(f"gmb-reply-gen:{review.id}", ttl_seconds=30)
    try:
        result = await service.automate_review(review_id=review.id, location_id=location.id)  # worker B
    finally:
        await worker_a.release_idempotency_lock(f"gmb-reply-gen:{review.id}")
        await worker_a.close()

    assert result["hold_reason"] == "REDIS_UNAVAILABLE"  # fail-closed: no processing at all
    assert (client.get_review_calls, client.update_review_reply_calls) == (0, 0)
    assert await _attempt_count(db_session, review.id) == 0  # nothing was generated or created either


# ----------------------------------------------------------------------
# Idempotency: the reply may already have landed
# ----------------------------------------------------------------------
@pytest.mark.parametrize("state", ["APPROVED", "PENDING", None])
async def test_a_reply_that_landed_despite_the_404_is_published_without_another_write(db_session, state):
    service, location, review, client, result = await _automated(
        db_session, write_errors=[_NF("nf")], reads=[{}, {"reviewReply": _reply(_DEFAULT_TEXT, state)}]
    )

    assert result["reply"]["workflow_status"] == "PUBLISHED"  # 8, 24
    assert client.update_review_reply_calls == 1  # 9: only the original 404 write — NO second updateReply
    attempt = await _current(db_session, review.id)
    assert attempt.published_text == _DEFAULT_TEXT and attempt.hold_reason is None and attempt.published_at
    await _one_generation_one_attempt(db_session, service, review)


async def test_a_different_business_reply_is_a_conflict_never_overwritten(db_session):
    foreign = "The owner replied directly on Google."
    service, location, review, client, result = await _automated(
        db_session, write_errors=[_NF("nf")], reads=[{}, {"reviewReply": _reply(foreign)}]
    )

    assert result["hold_reason"] == "GOOGLE_REPLY_EXISTS"  # 22: the existing conflict logic wins
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "CONFLICT"
    assert client.update_review_reply_calls == 1  # 23: no overwrite
    await _one_generation_one_attempt(db_session, service, review)


# ----------------------------------------------------------------------
# Rejected replies / policy violations: never retried, never regenerated
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "landed",
    [
        _reply(_DEFAULT_TEXT, "REJECTED"),
        _reply(_DEFAULT_TEXT, None, policyViolation={"reason": "SPAM"}),
        _reply(_DEFAULT_TEXT, "REJECTED", policyViolation={"reason": "SPAM"}),
    ],
)
async def test_a_landed_reply_that_google_reports_rejected_is_not_marked_published(db_session, landed):
    service, location, review, client, result = await _automated(
        db_session, write_errors=[_NF("nf")], reads=[{}, {"reviewReply": landed}]
    )

    assert result["hold_reason"] == REJECTED  # 25
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "PUBLISH_FAILED" and attempt.hold_reason == REJECTED
    assert attempt.published_text is None and attempt.approved_text == _DEFAULT_TEXT and attempt.origin == "AUTOMATION"
    assert client.update_review_reply_calls == 1  # not re-sent: the same text would be rejected again
    await _one_generation_one_attempt(db_session, service, review)

    for _ in range(3):  # 26: no retry loop, no regeneration, and a sync does not revive it
        await _sync(db_session, client, location, [{"reviews": [_raw(review)]}])
        assert review.id not in [r.id for r in await _eligible(db_session, location.id)]
        assert (await service.automate_review(review_id=review.id, location_id=location.id))["status"] == "skipped"
    assert client.update_review_reply_calls == 1
    await _one_generation_one_attempt(db_session, service, review)


async def test_a_retried_write_that_google_rejects_is_terminal_not_regenerated(db_session):
    rejected = {"comment": _DEFAULT_TEXT, "updateTime": "2026-08-01T00:00:00Z", "policyViolation": {"reason": "SPAM"}}
    service, location, review, client, result = await _automated(db_session, write_errors=[_NF("nf"), rejected])

    assert result["hold_reason"] == REJECTED
    assert client.update_review_reply_calls == 2  # the 404 and the (rejected) retry — no third
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "PUBLISH_FAILED" and attempt.published_text is None
    assert review.id not in [r.id for r in await _eligible(db_session, location.id)]
    await _one_generation_one_attempt(db_session, service, review)  # 18/26: never a new AI attempt


async def test_an_ordinary_rejected_write_response_keeps_its_existing_behaviour(db_session):
    """No 404 involved: the pre-existing automation path (hold `PUBLISH_FAILED`) is unchanged."""
    service, location, review, client = await _happy_path(db_session, uuid.uuid4())
    client.update_review_reply_queue[review.google_review_resource] = [
        {"comment": _DEFAULT_TEXT, "updateTime": "2026-08-01T00:00:00Z", "policyViolation": {"reason": "SPAM"}}
    ]

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "PUBLISH_FAILED"


# ----------------------------------------------------------------------
# Persistent write failure: falls back to the sync-driven ladder
# ----------------------------------------------------------------------
async def test_a_second_write_404_falls_back_to_the_sync_ladder_with_no_more_immediate_retries(db_session, recovery_backoffs):
    service, location, review, client, result = await _automated(db_session, write_errors=[_NF("nf")] * 4)

    assert result["hold_reason"] == REPLY  # 14/15
    assert client.update_review_reply_calls == 2 and len(recovery_backoffs) == 1  # 16: no further immediate retries
    assert location.next_review_sync_at <= utcnow()  # 17: the sync-based recovery was requested
    assert review.id not in [r.id for r in await _eligible(db_session, location.id)]  # 19: not due, no hot loop
    for _ in range(3):
        assert (await service.automate_review(review_id=review.id, location_id=location.id))["status"] == "skipped"
    assert (client.get_review_calls, client.update_review_reply_calls) == (2, 2)
    await _one_generation_one_attempt(db_session, service, review)  # 18

    # The sync-driven recovery run is ONE read + ONE write: it does not multiply Google traffic.
    await _sync(db_session, client, location, [{"reviews": [_raw(review)]}])
    await service.automate_review(review_id=review.id, location_id=location.id)
    assert (client.get_review_calls, client.update_review_reply_calls) == (3, 3)
    assert len(recovery_backoffs) == 1  # and pauses no further


async def test_the_recovery_read_failing_also_falls_back_without_a_second_write(db_session):
    service, location, review, client, result = await _automated(
        db_session, write_errors=[_NF("nf")], reads=[{}, GoogleReviewReadNotFoundError("gone")]
    )

    assert result["hold_reason"] == REPLY
    assert client.update_review_reply_calls == 1
    await _one_generation_one_attempt(db_session, service, review)


async def test_a_transient_failure_of_the_recovery_read_does_not_become_an_ai_retry(db_session):
    service, location, review, client, result = await _automated(
        db_session, write_errors=[_NF("nf")], reads=[{}, ExternalServiceException("503")]
    )

    assert result["hold_reason"] == REPLY  # NOT the generic PUBLISH_FAILED, which would regenerate
    await _one_generation_one_attempt(db_session, service, review)


# ----------------------------------------------------------------------
# Canonical resource
# ----------------------------------------------------------------------
async def test_the_immediate_retry_uses_the_canonical_resource_a_sync_refreshed_meanwhile(db_session, monkeypatch):
    client = FakeGoogleBusinessProfileClient()
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), client=client)
    old = review.google_review_resource
    new = f"{location.google_location_resource}/reviews/rev-1-canonical"
    client.update_review_reply_queue[old] = [_NF("nf")]

    async def _sync_worker_refreshes_the_row_during_the_pause(self, seconds):  # noqa: ARG001
        # The review-sync worker is ANOTHER process/session: it updates the row behind this
        # session's back, so the loaded `review` object stays stale unless the service reloads it.
        await db_session.execute(
            update(GmbReview)
            .where(GmbReview.id == review.id)
            .values(google_review_resource=new)
            .execution_options(synchronize_session=False)
        )
        assert review.google_review_resource == old  # the in-memory object really is stale

    monkeypatch.setattr(GmbReplyGenerationService, "_recovery_backoff", _sync_worker_refreshes_the_row_during_the_pause)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["reply"]["workflow_status"] == "PUBLISHED"
    assert client.get_review_call_log == [old, new]  # 27: the re-read used the NEW resource, not the stale one
    assert client.update_review_reply_call_log[-1] == (new, _DEFAULT_TEXT)  # 29: and so did the retried write
    rows = (await db_session.scalars(select(GmbReview).where(GmbReview.gmb_location_id == location.id))).all()
    assert len(rows) == 1 and rows[0].id == review.id  # 28/30: same row, no duplicate
    await _one_generation_one_attempt(db_session, service, review)


# ----------------------------------------------------------------------
# Manual publish
# ----------------------------------------------------------------------
async def test_a_manual_publish_gets_the_same_immediate_recovery(db_session, recovery_backoffs):
    owner_id = uuid.uuid4()
    service, review, client = await _approved_review(db_session, owner_id)
    client.update_review_reply_queue[review.google_review_resource] = [_NF("nf")]

    outcome = await service.publish(user_id=owner_id, review_id=review.id)

    assert outcome["reply"]["workflow_status"] == "PUBLISHED" and outcome["reply"]["published_text"]
    assert client.get_review_calls == 2 and client.update_review_reply_calls == 2 and len(recovery_backoffs) == 1


async def test_a_manual_retry_of_a_legacy_automation_attempt_recovers_without_ai_or_a_new_attempt(db_session):
    owner_id = uuid.uuid4()
    service, location, review, client = await _legacy_publish_failed_row(db_session, owner_id)
    generations = service._generator.calls
    attempts = await _attempt_count(db_session, review.id)
    client.update_review_reply_queue[review.google_review_resource] = [_NF("nf")]  # first write 404s, retry works

    outcome = await service.publish(user_id=owner_id, review_id=review.id)

    assert outcome["reply"]["workflow_status"] == "PUBLISHED"
    assert service._generator.calls == generations and await _attempt_count(db_session, review.id) == attempts  # 33, 34
    attempt = await _current(db_session, review.id)
    assert attempt.origin == "AUTOMATION" and attempt.approved_by == "AUTOMATION_RULE"  # provenance
    assert attempt.published_text == _DEFAULT_TEXT and attempt.hold_reason is None  # 32: approved text reused


async def test_a_failed_manual_immediate_recovery_does_not_touch_the_automation_ladder(db_session):
    service, location, review, client, _ = await _automated(db_session, write_errors=[_NF("nf")] * 2)
    assert (await _current(db_session, review.id)).hold_reason == REPLY
    client.update_review_reply_queue[review.google_review_resource] = [_NF("nf")] * 2

    with pytest.raises(GoogleReviewUnavailableException):
        await service.publish(user_id=(await _owner_of(db_session, location)), review_id=review.id)

    assert (await _current(db_session, review.id)).hold_reason == REPLY  # 35: not advanced, not reset
    await _one_generation_one_attempt(db_session, service, review)


async def _owner_of(db_session, location):
    from app.repositories.gmb_account_repository import GmbAccountRepository

    return (await GmbAccountRepository(db_session).get_by_id(location.gmb_account_id)).user_id


@pytest.mark.parametrize("state", ["APPROVED", "PENDING"])
async def test_a_manual_publish_over_an_existing_live_reply_is_still_a_conflict(db_session, state):
    owner_id = uuid.uuid4()
    service, review, client = await _approved_review(db_session, owner_id)
    res = review.google_review_resource
    client.get_review_queue[res] = [{"name": res, "reviewReply": _reply("Somebody else's live reply", state)}]

    with pytest.raises(ConflictException):
        await service.publish(user_id=owner_id, review_id=review.id)
    assert client.update_review_reply_calls == 0


async def test_an_owner_may_replace_a_reply_google_reports_rejected(db_session):
    owner_id = uuid.uuid4()
    service, review, client = await _approved_review(db_session, owner_id)
    res = review.google_review_resource
    client.get_review_queue[res] = [{"name": res, "reviewReply": _reply("Old wording", "REJECTED")}]

    outcome = await service.publish(user_id=owner_id, review_id=review.id)

    assert outcome["reply"]["workflow_status"] == "PUBLISHED"  # the rejected reply is not shown — not a conflict
    assert client.update_review_reply_calls == 1


# ----------------------------------------------------------------------
# Regression: every other write outcome is unchanged (no pause, no immediate retry)
# ----------------------------------------------------------------------
async def test_a_normal_write_needs_no_recovery(db_session, recovery_backoffs):  # 40
    service, location, review, client = await _happy_path(db_session, uuid.uuid4())

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["reply"]["workflow_status"] == "PUBLISHED"
    assert (client.get_review_calls, client.update_review_reply_calls) == (1, 1) and recovery_backoffs == []


@pytest.mark.parametrize(
    "errors",
    [
        [GooglePermissionDeniedError("denied")],
        [GoogleRateLimitedError("slow down")],
        [GoogleAuthExpiredError("expired"), GoogleAuthExpiredError("expired")],  # 401 also fails its one refresh-retry
        [ExternalServiceException("503")],  # 5xx / timeout -> the existing ambiguous-outcome reconciliation
    ],
)
async def test_non_404_write_failures_get_no_immediate_recovery(db_session, recovery_backoffs, errors):  # 42-47
    service, location, review, client, result = await _automated(db_session, write_errors=errors, reads=[{}, {}])

    assert result["hold_reason"] == "PUBLISH_FAILED"
    assert recovery_backoffs == []  # never paused
    assert client.update_review_reply_calls == len(errors)  # no extra write
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "PUBLISH_FAILED"  # the existing (generic) semantics, no 404 hold
    assert attempt.hold_reason in ("PUBLISH_FAILED", None)  # (ambiguous-outcome reconciliation leaves it unset)


async def test_a_read_404_is_still_the_p1_path_with_no_write_and_no_pause(db_session, recovery_backoffs):  # 41
    client = FakeGoogleBusinessProfileClient()
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), client=client)
    client.get_review_queue[review.google_review_resource] = [GoogleReviewReadNotFoundError("nf")]

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == GmbReviewNotFoundHold.READ.value
    assert client.update_review_reply_calls == 0 and recovery_backoffs == []


# ----------------------------------------------------------------------
# Logging: safe metadata only
# ----------------------------------------------------------------------
async def test_immediate_recovery_logs_carry_only_safe_metadata(db_session, caplog):
    caplog.set_level(logging.INFO)
    client = FakeGoogleBusinessProfileClient()
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), client=client)
    res = review.google_review_resource
    client.update_review_reply_queue[res] = [_NF("nf")]
    client.get_review_queue[res] = [{"name": res}, {"name": res, "reviewReply": _reply(_DEFAULT_TEXT, "PENDING")}]

    await service.automate_review(review_id=review.id, location_id=location.id)

    ours = [r for r in caplog.records if r.getMessage().startswith("gmb_reply_publish.reply_write_recovery")]
    assert [r.getMessage().rsplit("_", 1)[-1] for r in ours] == ["started", "read", "finished"]
    read = ours[1]
    assert read.google_reply_present is True and read.google_reply_matches_approved is True
    assert read.google_reply_state == "PENDING" and read.google_policy_violation_present is False
    assert ours[2].outcome == "published_existing_reply" and ours[2].recovery_stage == "immediate"
    dump = " ".join(str(r.__dict__) for r in ours)
    for forbidden in (_DEFAULT_TEXT, res, "http", "access_token", "fake-token"):
        assert forbidden not in dump

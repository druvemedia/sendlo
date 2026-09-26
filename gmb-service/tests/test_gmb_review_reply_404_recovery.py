"""P2 recovery: `reviews.get` = 200 but `reviews.updateReply` = 404.

The same approved attempt walks a small bounded ladder
(`REPLY -> REPLY_RETRY_1 -> REPLY_RETRY_2 -> PERSISTENT`). Each recovery run is
gated on a FRESH review sync (a P2 failure requests one immediately, even when
the review was in the latest sync), re-reads the review with the current
canonical resource, and only then re-sends the SAME approved text — or, when
Google already shows it, marks the attempt PUBLISHED without another write.
Never an AI call, never a new attempt row, never a deletion.

Rollback `db_session`, real migrated schema, `FakeGoogleBusinessProfileClient`.
"""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.models.enums import GmbReviewNotFoundHold
from app.models.gmb_review import GmbReview
from app.services.gmb_reply_generation_service import GoogleReviewUnavailableException
from app.services.google_client import GoogleReviewReadNotFoundError, GoogleReviewReplyNotFoundError
from sendlo_shared.utils import utcnow
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.test_gmb_reply_automation import _DEFAULT_TEXT, _current, _happy_path
from tests.test_gmb_review_404_publish import _attempt_count, _eligible, _raw, _sync

pytestmark = pytest.mark.asyncio

READ = GmbReviewNotFoundHold.READ.value
REPLY = GmbReviewNotFoundHold.REPLY.value
RETRY_1 = GmbReviewNotFoundHold.REPLY_RETRY_1.value
RETRY_2 = GmbReviewNotFoundHold.REPLY_RETRY_2.value
PERSISTENT = GmbReviewNotFoundHold.PERSISTENT.value


def _with_reply(raw: dict, comment: str, state: str = "APPROVED") -> dict:
    return {**raw, "reviewReply": {"comment": comment, "updateTime": raw["updateTime"], "reviewReplyState": state}}


async def _held_on_reply_404(db_session, *, owner_id=None):
    """A 4-5★ automation attempt that generated, auto-approved, read the review fine, then hit an
    `updateReply` 404 — the production P2 case. The location's next sync is scheduled an hour out
    (as in production, where the sync just ran), so any forced reconciliation is observable."""
    client = FakeGoogleBusinessProfileClient()
    service, location, review, client = await _happy_path(db_session, owner_id or uuid.uuid4(), client=client)
    location.next_review_sync_at = utcnow() + timedelta(hours=1)
    # The initial write 404s AND so does the one immediate retry -> the attempt falls back to the ladder.
    client.update_review_reply_queue[review.google_review_resource] = [GoogleReviewReplyNotFoundError("nf")] * 2
    result = await service.automate_review(review_id=review.id, location_id=location.id)
    return service, location, review, client, result


async def _assert_single_generation_and_attempt(db_session, service, review):
    assert service._generator.calls == 1  # ONE AI generation per logical approved attempt, ever
    assert await _attempt_count(db_session, review.id) == 1


# ----------------------------------------------------------------------
# P2 basics
# ----------------------------------------------------------------------
async def test_update_reply_404_enters_the_recovery_ladder_on_the_same_attempt(db_session):
    service, location, review, client, result = await _held_on_reply_404(db_session)

    assert result["status"] == "held" and result["hold_reason"] == REPLY
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "PUBLISH_FAILED" and attempt.hold_reason == REPLY
    assert attempt.approved_text == _DEFAULT_TEXT and attempt.approved_by == "AUTOMATION_RULE"  # unchanged
    assert attempt.origin == "AUTOMATION"
    assert client.get_review_calls == 2 and client.update_review_reply_calls == 2  # initial + ONE immediate retry
    await _assert_single_generation_and_attempt(db_session, service, review)
    assert (await db_session.get(GmbReview, review.id)) is not None  # never deleted


# ----------------------------------------------------------------------
# Forced, bounded reconciliation
# ----------------------------------------------------------------------
async def test_a_reply_404_forces_a_fresh_sync_even_when_the_review_was_in_the_latest_sync(db_session):
    client = FakeGoogleBusinessProfileClient()
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), client=client)
    location.last_review_sync_at = review.last_synced_at  # the latest sync DID return this review
    location.next_review_sync_at = utcnow() + timedelta(hours=1)
    client.update_review_reply_queue[review.google_review_resource] = [GoogleReviewReplyNotFoundError("nf")] * 2

    await service.automate_review(review_id=review.id, location_id=location.id)

    assert location.next_review_sync_at <= utcnow()  # being listed does not prove updateReply is ready


async def test_only_one_reconciliation_request_is_outstanding_for_repeated_failures(db_session):
    owner_id = uuid.uuid4()
    service, location, review, client, _ = await _held_on_reply_404(db_session, owner_id=owner_id)
    requested_at = location.next_review_sync_at
    assert requested_at <= utcnow()
    client.update_review_reply_queue[review.google_review_resource] = [GoogleReviewReplyNotFoundError("nf")] * 2

    with pytest.raises(GoogleReviewUnavailableException):  # the owner retries by hand: still 404
        await service.publish(user_id=owner_id, review_id=review.id)

    assert location.next_review_sync_at == requested_at  # already due: not re-requested, not pushed around
    # ...and a recovery-run failure requests none at all (natural cadence only).
    await _sync(db_session, client, location, [{"reviews": [_raw(review)]}])
    after_sync = location.next_review_sync_at
    client.update_review_reply_queue[review.google_review_resource] = [GoogleReviewReplyNotFoundError("nf")]
    await service.automate_review(review_id=review.id, location_id=location.id)
    assert location.next_review_sync_at == after_sync


async def test_a_read_404_still_does_not_force_a_resync_when_the_review_was_in_the_latest_sync(db_session):
    """P1 behaviour unchanged."""
    client = FakeGoogleBusinessProfileClient()
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), client=client)
    location.last_review_sync_at = review.last_synced_at
    scheduled = utcnow() + timedelta(hours=1)
    location.next_review_sync_at = scheduled
    client.get_review_queue[review.google_review_resource] = [GoogleReviewReadNotFoundError("nf")]

    await service.automate_review(review_id=review.id, location_id=location.id)

    assert location.next_review_sync_at == scheduled


# ----------------------------------------------------------------------
# Recovery: fresh sync -> re-GET -> the SAME reply
# ----------------------------------------------------------------------
async def test_recovery_after_the_fresh_sync_republishes_the_same_reply(db_session):
    service, location, review, client, _ = await _held_on_reply_404(db_session)
    assert review.id not in [r.id for r in await _eligible(db_session, location.id)]  # not due until a sync

    await _sync(db_session, client, location, [{"reviews": [_raw(review)]}])
    assert [r.id for r in await _eligible(db_session, location.id)] == [review.id]  # 28: due now

    outcome = await service.automate_review(review_id=review.id, location_id=location.id)

    assert outcome["reply"]["workflow_status"] == "PUBLISHED"
    assert client.get_review_calls == 3  # initial + immediate re-read + the recovery run's read, before its write
    assert client.update_review_reply_calls == 3
    assert client.update_review_reply_call_log[-1] == (review.google_review_resource, _DEFAULT_TEXT)
    attempt = await _current(db_session, review.id)
    assert attempt.hold_reason is None and attempt.published_text == _DEFAULT_TEXT
    assert attempt.origin == "AUTOMATION" and attempt.approved_by == "AUTOMATION_RULE"  # provenance
    await _assert_single_generation_and_attempt(db_session, service, review)  # 29
    assert await _eligible(db_session, location.id) == []


async def test_recovery_uses_the_refreshed_canonical_resource_on_the_same_review_row(db_session, caplog):
    caplog.set_level(logging.INFO)
    service, location, review, client, _ = await _held_on_reply_404(db_session)
    old_resource = review.google_review_resource
    new_resource = f"{location.google_location_resource}/reviews/rev-1-canonical"
    client.get_review_queue[old_resource] = [GoogleReviewReadNotFoundError("dead")] * 3
    client.update_review_reply_queue[old_resource] = [GoogleReviewReplyNotFoundError("dead")] * 3

    await _sync(db_session, client, location, [{"reviews": [_raw(review, name=new_resource)]}])

    rows = (await db_session.scalars(select(GmbReview).where(GmbReview.gmb_location_id == location.id))).all()
    assert len(rows) == 1 and rows[0].id == review.id  # 25/26: same logical row, no duplicate
    assert rows[0].google_review_resource == new_resource
    outcome = await service.automate_review(review_id=review.id, location_id=location.id)

    assert outcome["reply"]["workflow_status"] == "PUBLISHED"
    assert client.get_review_call_log[-1] == new_resource  # 27: re-read on the NEW resource
    assert client.update_review_reply_call_log[-1] == (new_resource, _DEFAULT_TEXT)
    await _assert_single_generation_and_attempt(db_session, service, review)
    refreshed = [r for r in caplog.records if r.getMessage() == "gmb_review.canonical_resource_refreshed"]
    assert len(refreshed) == 1
    assert "http" not in str(refreshed[0].__dict__) and "rev-1-canonical" not in str(refreshed[0].__dict__)


# ----------------------------------------------------------------------
# Idempotency: the reply may already have landed
# ----------------------------------------------------------------------
@pytest.mark.parametrize("sync_records_the_reply", [False, True])
async def test_a_reply_that_already_landed_is_marked_published_without_another_write(db_session, sync_records_the_reply):
    service, location, review, client, _ = await _held_on_reply_404(db_session)
    res = review.google_review_resource
    client.get_review_queue[res] = [{"name": res, "reviewReply": {"comment": _DEFAULT_TEXT, "reviewReplyState": "APPROVED"}}]
    raw = _with_reply(_raw(review), _DEFAULT_TEXT) if sync_records_the_reply else _raw(review)
    await _sync(db_session, client, location, [{"reviews": [raw]}])
    assert review.id in [r.id for r in await _eligible(db_session, location.id)]  # even with a synced reply

    outcome = await service.automate_review(review_id=review.id, location_id=location.id)

    assert outcome["reply"]["workflow_status"] == "PUBLISHED"  # 14
    assert client.update_review_reply_calls == 2  # only the initial + immediate-retry 404 writes: no further one
    attempt = await _current(db_session, review.id)
    assert attempt.published_text == _DEFAULT_TEXT and attempt.hold_reason is None and attempt.published_at is not None
    await _assert_single_generation_and_attempt(db_session, service, review)
    assert await _eligible(db_session, location.id) == []


@pytest.mark.parametrize("sync_records_the_reply", [False, True])
async def test_a_different_business_reply_found_during_recovery_is_a_conflict_never_overwritten(
    db_session, sync_records_the_reply
):
    service, location, review, client, _ = await _held_on_reply_404(db_session)
    res = review.google_review_resource
    foreign = "A different reply the owner wrote directly on Google."
    client.get_review_queue[res] = [{"name": res, "reviewReply": {"comment": foreign}}]
    raw = _with_reply(_raw(review), foreign) if sync_records_the_reply else _raw(review)
    await _sync(db_session, client, location, [{"reviews": [raw]}])

    outcome = await service.automate_review(review_id=review.id, location_id=location.id)

    assert outcome["hold_reason"] == "GOOGLE_REPLY_EXISTS"  # the existing conflict logic wins
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "CONFLICT" and attempt.hold_reason == "GOOGLE_REPLY_EXISTS"
    assert client.update_review_reply_calls == 2  # never overwrote it (only the two earlier 404 writes)
    await _assert_single_generation_and_attempt(db_session, service, review)
    assert review.id not in [r.id for r in await _eligible(db_session, location.id)]  # terminal


# ----------------------------------------------------------------------
# Bounded: transient holds, then finally persistent
# ----------------------------------------------------------------------
async def test_repeated_write_404s_walk_the_ladder_one_rung_per_fresh_sync_then_stop(db_session):
    service, location, review, client, _ = await _held_on_reply_404(db_session)
    res = review.google_review_resource
    client.update_review_reply_queue[res] = [GoogleReviewReplyNotFoundError("nf")] * 5

    expected = [RETRY_1, RETRY_2, PERSISTENT]
    for rung in expected:
        # Not due before a fresh sync: no Google call, no processing.
        calls_before = (client.get_review_calls, client.update_review_reply_calls)
        assert review.id not in [r.id for r in await _eligible(db_session, location.id)]
        assert (await service.automate_review(review_id=review.id, location_id=location.id))["status"] == "skipped"
        assert (client.get_review_calls, client.update_review_reply_calls) == calls_before

        await _sync(db_session, client, location, [{"reviews": [_raw(review)]}])
        result = await service.automate_review(review_id=review.id, location_id=location.id)

        assert result["hold_reason"] == rung  # 21: transient rungs first, terminal only when exhausted
        attempt = await _current(db_session, review.id)
        assert attempt.hold_reason == rung and attempt.workflow_status == "PUBLISH_FAILED"

    # exhausted: initial run (GET+write, immediate re-GET+retry) + exactly 3 recovery runs
    # (each 1 GET + 1 write), then nothing, ever
    assert (client.get_review_calls, client.update_review_reply_calls) == (5, 5)
    for _ in range(3):  # 22: no infinite scanner loop
        await _sync(db_session, client, location, [{"reviews": [_raw(review)]}])
        assert review.id not in [r.id for r in await _eligible(db_session, location.id)]
        assert (await service.automate_review(review_id=review.id, location_id=location.id))["status"] == "skipped"
    assert (client.get_review_calls, client.update_review_reply_calls) == (5, 5)
    await _assert_single_generation_and_attempt(db_session, service, review)  # 23
    kept = await db_session.get(GmbReview, review.id)
    assert kept is not None and (await _current(db_session, review.id)).approved_text == _DEFAULT_TEXT


async def test_a_recovery_that_recovers_on_the_second_try_publishes_the_same_reply(db_session):
    service, location, review, client, _ = await _held_on_reply_404(db_session)
    client.update_review_reply_queue[review.google_review_resource] = [GoogleReviewReplyNotFoundError("still")]

    await _sync(db_session, client, location, [{"reviews": [_raw(review)]}])
    assert (await service.automate_review(review_id=review.id, location_id=location.id))["hold_reason"] == RETRY_1
    await _sync(db_session, client, location, [{"reviews": [_raw(review)]}])
    outcome = await service.automate_review(review_id=review.id, location_id=location.id)  # write works now

    assert outcome["reply"]["workflow_status"] == "PUBLISHED"
    attempt = await _current(db_session, review.id)
    assert attempt.hold_reason is None and attempt.published_text == _DEFAULT_TEXT
    assert client.update_review_reply_calls == 4  # 2 initial 404s, recovery-1 404, recovery-2 success
    await _assert_single_generation_and_attempt(db_session, service, review)


async def test_a_get_404_during_a_p2_recovery_advances_the_ladder_and_never_writes(db_session):
    service, location, review, client, _ = await _held_on_reply_404(db_session)
    client.get_review_queue[review.google_review_resource] = [GoogleReviewReadNotFoundError("gone")] * 3
    hold_sequence = []

    for _ in range(3):  # every recovery run's read 404s
        await _sync(db_session, client, location, [{"reviews": [_raw(review)]}])
        hold_sequence.append((await service.automate_review(review_id=review.id, location_id=location.id))["hold_reason"])

    assert hold_sequence == [RETRY_1, RETRY_2, PERSISTENT]  # monotone: read/write 404s cannot ping-pong
    assert client.update_review_reply_calls == 2  # no further write while the read fails (only the initial two)
    await _assert_single_generation_and_attempt(db_session, service, review)  # P1-style: same attempt, no AI
    assert (await db_session.get(GmbReview, review.id)) is not None


async def test_p1_read_404_keeps_its_single_recovery_ladder(db_session):
    """Unchanged: READ -> one recovery -> PERSISTENT (not the longer P2 ladder)."""
    client = FakeGoogleBusinessProfileClient()
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), client=client)
    client.get_review_queue[review.google_review_resource] = [GoogleReviewReadNotFoundError("nf")] * 2
    assert (await service.automate_review(review_id=review.id, location_id=location.id))["hold_reason"] == READ
    await _sync(db_session, client, location, [{"reviews": [_raw(review)]}])

    second = await service.automate_review(review_id=review.id, location_id=location.id)

    assert second["hold_reason"] == PERSISTENT
    await _assert_single_generation_and_attempt(db_session, service, review)


# ----------------------------------------------------------------------
# Manual publish keeps working and never moves the automation ladder
# ----------------------------------------------------------------------
async def test_a_manual_retry_of_a_p2_hold_reuses_the_text_and_does_not_consume_the_recovery_budget(db_session):
    owner_id = uuid.uuid4()
    service, location, review, client, _ = await _held_on_reply_404(db_session, owner_id=owner_id)
    res = review.google_review_resource
    client.update_review_reply_queue[res] = [GoogleReviewReplyNotFoundError("nf")] * 2
    await _sync(db_session, client, location, [{"reviews": [_raw(review)]}])
    await service.automate_review(review_id=review.id, location_id=location.id)  # automation: RETRY_1
    assert (await _current(db_session, review.id)).hold_reason == RETRY_1

    for _ in range(2):  # manual retries that still 404: no advance, no reset
        client.update_review_reply_queue[res] = [GoogleReviewReplyNotFoundError("nf")] * 2
        with pytest.raises(GoogleReviewUnavailableException):
            await service.publish(user_id=owner_id, review_id=review.id)
    assert (await _current(db_session, review.id)).hold_reason == RETRY_1

    outcome = await service.publish(user_id=owner_id, review_id=review.id)  # 33: succeeds, clears the hold

    assert outcome["reply"]["workflow_status"] == "PUBLISHED" and outcome["reply"]["hold_reason"] is None
    assert client.update_review_reply_call_log[-1] == (res, _DEFAULT_TEXT)  # 31: the approved text, reused
    await _assert_single_generation_and_attempt(db_session, service, review)


async def test_a_manual_retry_never_revives_a_persistent_hold(db_session):
    owner_id = uuid.uuid4()
    service, location, review, client, _ = await _held_on_reply_404(db_session, owner_id=owner_id)
    res = review.google_review_resource
    client.update_review_reply_queue[res] = [GoogleReviewReplyNotFoundError("nf")] * 3
    for _ in range(3):
        await _sync(db_session, client, location, [{"reviews": [_raw(review)]}])
        await service.automate_review(review_id=review.id, location_id=location.id)
    assert (await _current(db_session, review.id)).hold_reason == PERSISTENT

    client.update_review_reply_queue[res] = [GoogleReviewReplyNotFoundError("nf")] * 2
    with pytest.raises(GoogleReviewUnavailableException):
        await service.publish(user_id=owner_id, review_id=review.id)

    assert (await _current(db_session, review.id)).hold_reason == PERSISTENT
    await _sync(db_session, client, location, [{"reviews": [_raw(review)]}])
    assert review.id not in [r.id for r in await _eligible(db_session, location.id)]


# ----------------------------------------------------------------------
# Logging: safe metadata only
# ----------------------------------------------------------------------
async def test_recovery_logs_carry_only_safe_metadata(db_session, caplog):
    caplog.set_level(logging.INFO)
    service, location, review, client, _ = await _held_on_reply_404(db_session)
    res = review.google_review_resource
    await _sync(db_session, client, location, [{"reviews": [_raw(review)]}])
    await service.automate_review(review_id=review.id, location_id=location.id)

    names = [r.getMessage() for r in caplog.records]
    for expected in (
        "gmb_reply_publish.review_not_found",
        "gmb_reply_automation.review_404_recovery_started",
        "gmb_reply_automation.review_404_recovery_read",
        "gmb_reply_automation.review_404_recovery_finished",
    ):
        assert expected in names
    ours = [r for r in caplog.records if r.getMessage().startswith(("gmb_reply_publish.review_not_found", "gmb_reply_automation.review_404"))]
    first = next(r for r in ours if r.getMessage() == "gmb_reply_publish.review_not_found")
    assert first.reconciliation_requested is True and first.operation == "UPDATE_REPLY" and first.recovery_attempt == 0
    read = next(r for r in ours if r.getMessage().endswith("recovery_read"))
    assert read.google_reply_present is False and read.google_reply_matches_approved is False
    started = next(r for r in ours if r.getMessage().endswith("recovery_started"))
    assert started.recovery_attempt == 1 and started.reconciliation_completed is True
    finished = next(r for r in ours if r.getMessage().endswith("recovery_finished"))
    assert finished.outcome == "published"
    dump = " ".join(str(r.__dict__) for r in ours)
    for forbidden in (_DEFAULT_TEXT, res, "http", "access_token", "fake-token"):
        assert forbidden not in dump

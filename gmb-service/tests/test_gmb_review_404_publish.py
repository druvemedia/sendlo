"""Review-resource 404 (`reviews.get` / `reviews.updateReply`) handling.

The invariant under test: a Google 404 on a review resource must NEVER cause
another AI generation or attempt row, never delete/alter the review, and is
bounded — at most ONE recovery publish of the SAME approved attempt, run only
after a LATER successful review sync returned the review. Reconciliation goes
through the real `ReviewSyncService` (no second implementation).

Run against the real migrated `gmb` schema via the rollback `db_session`
fixture, with `FakeGoogleBusinessProfileClient` standing in for Google.
"""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core.config import Settings, get_settings
from app.models.enums import GmbReviewNotFoundHold
from app.models.gmb_review import GmbReview
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_reply_generation_attempt_repository import (
    GmbReplyGenerationAttemptRepository,
)
from app.repositories.gmb_review_repository import GmbReviewRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.gmb_reply_generation_service import GoogleReviewUnavailableException
from app.services.google_client import (
    GoogleAuthExpiredError,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
    GoogleReviewReadNotFoundError,
    GoogleReviewReplyNotFoundError,
)
from app.services.oauth_service import GmbOAuthService
from app.services.review_sync_service import ReviewSyncService
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.utils import utcnow
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.test_gmb_reply_automation import _DEFAULT_TEXT, _current, _happy_path
from tests.test_gmb_reply_publishing_service import _approved_review

pytestmark = pytest.mark.asyncio

READ = GmbReviewNotFoundHold.READ.value
REPLY = GmbReviewNotFoundHold.REPLY.value
PERSISTENT = GmbReviewNotFoundHold.PERSISTENT.value
_MAX_ATTEMPTS = get_settings().gmb_reply_automation_max_attempts_per_review


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------
def _sync_service(db, client, *, settings: Settings | None = None) -> ReviewSyncService:
    settings = settings or get_settings()
    account_repo = GmbAccountRepository(db)
    oauth = GmbOAuthService(
        settings=settings,
        oauth_state_repo=OAuthStateRepository(db),
        gmb_account_repo=account_repo,
        google_client=client,
    )
    return ReviewSyncService(
        settings=settings,
        oauth_service=oauth,
        google_client=client,
        account_repo=account_repo,
        location_repo=GmbLocationRepository(db),
        review_repo=GmbReviewRepository(db),
        event_publisher=None,
    )


def _raw(review: GmbReview, *, name: str | None = None, review_id: str | None = None) -> dict:
    """What Google's LIST would return for `review` (same revision, so the
    sync does not look like a review-content change)."""
    return {
        "name": name or review.google_review_resource,
        "reviewId": review_id or review.google_review_id,
        "reviewer": {"displayName": "Priya S.", "isAnonymous": False},
        "starRating": "FIVE",
        "comment": review.comment,
        "createTime": review.google_create_time.isoformat(),
        "updateTime": review.google_update_time.isoformat(),
    }


async def _sync(db, client, location, pages, *, settings=None):
    client.review_pages[location.google_location_resource] = pages
    account = await GmbAccountRepository(db).get_by_id(location.gmb_account_id)
    return await _sync_service(db, client, settings=settings).sync_location(location=location, account=account)


async def _attempt_count(db, review_id) -> int:
    return await GmbReplyGenerationAttemptRepository(db).count_for_review(review_id)


async def _eligible(db, location_id):
    return await GmbReviewRepository(db).list_eligible_for_automation(
        location_id, now=utcnow(), limit=10, max_automation_attempts=_MAX_ATTEMPTS
    )


async def _held_on_get_404(db_session, *, client=None):
    """A 4-5★ automation attempt that generated, auto-approved, then hit a
    review GET 404 — the production P1 incident."""
    client = client or FakeGoogleBusinessProfileClient()
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), client=client)
    client.get_review_queue[review.google_review_resource] = [GoogleReviewReadNotFoundError("nf")]
    result = await service.automate_review(review_id=review.id, location_id=location.id)
    return service, location, review, client, result


# ----------------------------------------------------------------------
# P1 — GET review 404
# ----------------------------------------------------------------------
async def test_get_404_holds_the_attempt_with_no_write_no_second_ai_and_no_new_attempt(db_session, caplog):
    caplog.set_level(logging.INFO)
    service, location, review, client, result = await _held_on_get_404(db_session)

    assert result["status"] == "held" and result["hold_reason"] == READ
    assert client.update_review_reply_calls == 0  # 7: never reached the write
    assert service._generator.calls == 1  # 8: exactly the one original generation
    assert await _attempt_count(db_session, review.id) == 1  # 9: no attempt 2/3
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "PUBLISH_FAILED"
    assert attempt.hold_reason == READ
    assert attempt.approved_text == _DEFAULT_TEXT  # 12: approved text preserved on the same attempt
    assert attempt.approved_by == "AUTOMATION_RULE"

    # Safe observability: operation/attempt/state, never text, tokens or URLs.
    records = [r for r in caplog.records if r.getMessage() == "gmb_reply_publish.review_not_found"]
    assert len(records) == 1
    assert records[0].operation == "GET_REVIEW" and records[0].hold_reason == READ and records[0].attempt == 1
    assert _DEFAULT_TEXT not in str(records[0].__dict__)
    assert "http" not in str(records[0].__dict__)


async def test_repeated_scanner_cycles_never_generate_again_after_a_get_404(db_session):
    service, location, review, client, _ = await _held_on_get_404(db_session)

    for _ in range(4):  # what the worker would do over the next cycles
        assert await _eligible(db_session, location.id) == []
        again = await service.automate_review(review_id=review.id, location_id=location.id)
        assert again["status"] == "skipped"

    assert service._generator.calls == 1
    assert client.get_review_calls == 1  # not even another Google read
    assert await _attempt_count(db_session, review.id) == 1


# ----------------------------------------------------------------------
# P2 — GET ok, updateReply 404
# ----------------------------------------------------------------------
async def test_update_reply_404_holds_the_attempt_with_no_second_ai_and_no_new_attempt(db_session):
    service, location, review, client = await _happy_path(db_session, uuid.uuid4())
    # the initial write AND the one immediate retry both 404
    client.update_review_reply_queue[review.google_review_resource] = [GoogleReviewReplyNotFoundError("nf")] * 2

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["status"] == "held" and result["hold_reason"] == REPLY
    assert client.get_review_calls == 2 and client.update_review_reply_calls == 2  # 10
    assert service._generator.calls == 1
    assert await _attempt_count(db_session, review.id) == 1  # 11
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "PUBLISH_FAILED" and attempt.hold_reason == REPLY
    assert attempt.approved_text == _DEFAULT_TEXT

    for _ in range(3):
        assert await _eligible(db_session, location.id) == []
        assert (await service.automate_review(review_id=review.id, location_id=location.id))["status"] == "skipped"
    assert service._generator.calls == 1 and client.update_review_reply_calls == 2
    assert client.get_review_calls == 2  # no repeated Google read on later cycles either


async def test_ambiguous_write_followed_by_a_review_404_read_is_held_not_regenerated(db_session):
    service, location, review, client = await _happy_path(db_session, uuid.uuid4())
    res = review.google_review_resource
    client.update_review_reply_queue[res] = [ExternalServiceException("timed out")]
    client.get_review_queue[res] = [{"name": res}, GoogleReviewReadNotFoundError("nf")]

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == READ
    assert service._generator.calls == 1 and await _attempt_count(db_session, review.id) == 1


# ----------------------------------------------------------------------
# No deletion / no retention or identity change
# ----------------------------------------------------------------------
async def test_a_404_never_deletes_or_alters_the_review(db_session):
    service, location, review, client, _ = await _held_on_get_404(db_session)
    before = (review.google_review_id, review.google_review_resource, review.content_retention_expires_at,
              review.last_synced_at, review.google_update_time)

    row = await db_session.get(GmbReview, review.id)

    assert row is not None
    assert (row.google_review_id, row.google_review_resource, row.content_retention_expires_at,
            row.last_synced_at, row.google_update_time) == before


# ----------------------------------------------------------------------
# Resync request uses the existing sync cadence
# ----------------------------------------------------------------------
async def test_a_review_not_seen_in_the_latest_sync_asks_for_an_early_resync(db_session):
    client = FakeGoogleBusinessProfileClient()
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), client=client)
    location.last_review_sync_at = review.last_synced_at + timedelta(minutes=5)  # a newer sync did not return it
    location.next_review_sync_at = utcnow() + timedelta(hours=1)
    client.get_review_queue[review.google_review_resource] = [GoogleReviewReadNotFoundError("nf")]

    await service.automate_review(review_id=review.id, location_id=location.id)

    assert location.next_review_sync_at <= utcnow()


async def test_a_review_confirmed_in_the_latest_sync_does_not_force_a_resync(db_session):
    client = FakeGoogleBusinessProfileClient()
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), client=client)
    location.last_review_sync_at = review.last_synced_at  # the latest sync returned this exact review
    scheduled = utcnow() + timedelta(hours=1)
    location.next_review_sync_at = scheduled
    client.get_review_queue[review.google_review_resource] = [GoogleReviewReadNotFoundError("nf")]

    await service.automate_review(review_id=review.id, location_id=location.id)

    assert location.next_review_sync_at == scheduled  # normal cadence is the reconciliation


# ----------------------------------------------------------------------
# Recovery: a later successful sync reactivates ONE re-publish of the same attempt
# ----------------------------------------------------------------------
async def test_a_later_sync_that_returns_the_review_reactivates_a_same_attempt_republish(db_session):
    service, location, review, client, _ = await _held_on_get_404(db_session)
    assert await _eligible(db_session, location.id) == []  # held until a later sync

    result = await _sync(db_session, client, location, [{"reviews": [_raw(review)]}])
    assert result.new_count == 0  # 15: no duplicate/new logical review
    assert [r.id for r in await _eligible(db_session, location.id)] == [review.id]  # 18: reactivated

    outcome = await service.automate_review(review_id=review.id, location_id=location.id)

    assert outcome["reply"]["workflow_status"] == "PUBLISHED"
    assert service._generator.calls == 1  # still the single original generation
    assert await _attempt_count(db_session, review.id) == 1
    attempt = await _current(db_session, review.id)
    assert attempt.hold_reason is None and attempt.published_text == _DEFAULT_TEXT
    assert client.update_review_reply_call_log == [(review.google_review_resource, _DEFAULT_TEXT)]
    assert await _eligible(db_session, location.id) == []


async def test_canonical_resource_correction_republishes_to_the_new_resource_on_the_same_row(db_session):
    service, location, review, client, _ = await _held_on_get_404(db_session)
    old_resource = review.google_review_resource
    new_resource = f"{location.google_location_resource}/reviews/rev-1-canonical"
    client.get_review_queue[old_resource] = [GoogleReviewReadNotFoundError("nf")] * 3  # the old name stays dead

    await _sync(db_session, client, location, [{"reviews": [_raw(review, name=new_resource)]}])

    rows = (await db_session.scalars(select(GmbReview).where(GmbReview.gmb_location_id == location.id))).all()
    assert len(rows) == 1 and rows[0].id == review.id  # 14/15: same logical row, no duplicate
    assert rows[0].google_review_resource == new_resource
    outcome = await service.automate_review(review_id=review.id, location_id=location.id)

    assert outcome["reply"]["workflow_status"] == "PUBLISHED"
    assert client.update_review_reply_call_log == [(new_resource, _DEFAULT_TEXT)]
    assert service._generator.calls == 1 and await _attempt_count(db_session, review.id) == 1


async def test_recovery_is_bounded_a_second_404_is_final_for_automation(db_session):
    service, location, review, client, _ = await _held_on_get_404(db_session)
    client.get_review_queue[review.google_review_resource] = [GoogleReviewReadNotFoundError("nf again")]
    await _sync(db_session, client, location, [{"reviews": [_raw(review)]}])

    second = await service.automate_review(review_id=review.id, location_id=location.id)

    assert second["hold_reason"] == PERSISTENT
    attempt = await _current(db_session, review.id)
    assert attempt.hold_reason == PERSISTENT and attempt.workflow_status == "PUBLISH_FAILED"

    # Any number of further syncs/cycles: never selected, never processed.
    for _ in range(3):
        await _sync(db_session, client, location, [{"reviews": [_raw(review)]}])
        assert await _eligible(db_session, location.id) == []
        assert (await service.automate_review(review_id=review.id, location_id=location.id))["status"] == "skipped"
    assert client.get_review_calls == 2  # 19: original + the single recovery, ever
    assert service._generator.calls == 1 and await _attempt_count(db_session, review.id) == 1
    assert client.update_review_reply_calls == 0


async def test_recovery_republish_that_hits_an_update_reply_404_also_ends_persistent(db_session):
    service, location, review, client, _ = await _held_on_get_404(db_session)
    client.update_review_reply_queue[review.google_review_resource] = [GoogleReviewReplyNotFoundError("nf")]
    await _sync(db_session, client, location, [{"reviews": [_raw(review)]}])

    second = await service.automate_review(review_id=review.id, location_id=location.id)

    assert second["hold_reason"] == PERSISTENT
    assert service._generator.calls == 1 and await _attempt_count(db_session, review.id) == 1


# ----------------------------------------------------------------------
# LIST absence / incompleteness never deletes or escalates
# ----------------------------------------------------------------------
async def test_complete_list_that_omits_the_review_does_not_delete_or_reactivate_it(db_session):
    service, location, review, client, _ = await _held_on_get_404(db_session)
    raw_other = _raw(review, name=f"{location.google_location_resource}/reviews/rev-other", review_id="rev-other")

    result = await _sync(db_session, client, location, [{"reviews": [raw_other]}])  # complete: no nextPageToken

    assert result.status.value == "OK"
    kept = await db_session.get(GmbReview, review.id)
    assert kept is not None  # 16: absence never deletes
    assert kept.content_retention_expires_at > utcnow()  # retention untouched
    attempt = await _current(db_session, review.id)
    assert attempt.hold_reason == READ  # still held, not escalated, not reactivated
    # (the sync legitimately discovered ANOTHER new review, which is eligible — ours is not)
    assert review.id not in [r.id for r in await _eligible(db_session, location.id)]
    assert service._generator.calls == 1


async def test_page_capped_incomplete_list_is_not_treated_as_deletion(db_session):
    service, location, review, client, _ = await _held_on_get_404(db_session)
    capped = Settings(GMB_REVIEW_SYNC_MAX_PAGES=1)
    other = _raw(review, name=f"{location.google_location_resource}/reviews/rev-other", review_id="rev-other")

    result = await _sync(
        db_session, client, location,
        [{"reviews": [other], "nextPageToken": "page-2"}, {"reviews": [_raw(review)]}],
        settings=capped,
    )

    assert result.pages_fetched == 1  # 17: the walk stopped at the cap, page 2 (with our review) never read
    assert await db_session.get(GmbReview, review.id) is not None
    attempt = await _current(db_session, review.id)
    assert attempt.hold_reason == READ and attempt.workflow_status == "PUBLISH_FAILED"
    assert review.id not in [r.id for r in await _eligible(db_session, location.id)]

    # A later complete walk that does return it reactivates it.
    await _sync(db_session, client, location, [{"reviews": [_raw(review)]}])
    assert review.id in [r.id for r in await _eligible(db_session, location.id)]


# ----------------------------------------------------------------------
# Manual publish
# ----------------------------------------------------------------------
async def test_manual_publish_get_404_is_a_distinct_controlled_failure_without_regeneration(db_session):
    owner_id = uuid.uuid4()
    service, review, client = await _approved_review(db_session, owner_id)
    client.get_review_queue[review.google_review_resource] = [GoogleReviewReadNotFoundError("nf")]

    with pytest.raises(GoogleReviewUnavailableException) as exc_info:  # 20
        await service.publish(user_id=owner_id, review_id=review.id)

    exc = exc_info.value
    assert isinstance(exc, ExternalServiceException) and exc.status_code == 502
    assert exc.error_code == "GOOGLE_REVIEW_NOT_FOUND"
    assert "http" not in exc.message and "accounts/" not in exc.message
    status = await service.get_status(user_id=owner_id, review_id=review.id)
    assert status["reply"]["workflow_status"] == "PUBLISH_FAILED"  # unchanged owner-facing state
    assert status["reply"]["hold_reason"] == READ  # ...with the distinguishing reason
    assert client.update_review_reply_calls == 0
    assert await _attempt_count(db_session, review.id) == 1  # 22: no regeneration


async def test_manual_publish_update_reply_404_is_a_distinct_controlled_failure(db_session):
    owner_id = uuid.uuid4()
    service, review, client = await _approved_review(db_session, owner_id)
    client.update_review_reply_queue[review.google_review_resource] = [GoogleReviewReplyNotFoundError("nf")] * 2

    with pytest.raises(GoogleReviewUnavailableException):  # 21
        await service.publish(user_id=owner_id, review_id=review.id)

    status = await service.get_status(user_id=owner_id, review_id=review.id)
    assert status["reply"]["hold_reason"] == REPLY and status["reply"]["workflow_status"] == "PUBLISH_FAILED"
    assert client.update_review_reply_calls == 2  # the write and its one immediate retry
    assert await _attempt_count(db_session, review.id) == 1


async def test_manual_retry_is_never_escalated_and_clears_the_hold_on_success(db_session):
    owner_id = uuid.uuid4()
    service, review, client = await _approved_review(db_session, owner_id)
    res = review.google_review_resource
    client.get_review_queue[res] = [GoogleReviewReadNotFoundError("nf"), GoogleReviewReadNotFoundError("nf")]

    for _ in range(2):
        with pytest.raises(GoogleReviewUnavailableException):
            await service.publish(user_id=owner_id, review_id=review.id)
    assert (await service.get_status(user_id=owner_id, review_id=review.id))["reply"]["hold_reason"] == READ

    outcome = await service.publish(user_id=owner_id, review_id=review.id)  # the 404 has cleared

    assert outcome["reply"]["workflow_status"] == "PUBLISHED"
    assert outcome["reply"]["hold_reason"] is None
    assert await _attempt_count(db_session, review.id) == 1


# ----------------------------------------------------------------------
# Regressions: nothing else changed
# ----------------------------------------------------------------------
async def test_a_200_get_and_200_update_reply_still_publishes(db_session):  # 29
    service, location, review, client = await _happy_path(db_session, uuid.uuid4())

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["reply"]["workflow_status"] == "PUBLISHED"
    assert (await _current(db_session, review.id)).hold_reason is None


async def test_an_untyped_404_keeps_the_old_publish_failed_retry_behaviour(db_session):  # 30
    """Only the review-typed subclasses get the new handling; a plain
    `GoogleResourceNotFoundError` (e.g. any other resource) is exactly as before."""
    service, location, review, client = await _happy_path(db_session, uuid.uuid4())
    client.get_review_queue[review.google_review_resource] = [GoogleResourceNotFoundError("plain 404")]

    first = await service.automate_review(review_id=review.id, location_id=location.id)
    assert first["hold_reason"] == "PUBLISH_FAILED"
    assert (await _current(db_session, review.id)).hold_reason == "PUBLISH_FAILED"

    second = await service.automate_review(review_id=review.id, location_id=location.id)

    assert service._generator.calls == 2  # the old (bounded) retry-with-regeneration path, untouched
    assert await _attempt_count(db_session, review.id) == 2
    assert second["reply"]["workflow_status"] == "PUBLISHED"


@pytest.mark.parametrize(
    "error",
    [GooglePermissionDeniedError("denied"), GoogleRateLimitedError("slow down"), GoogleAuthExpiredError("expired")],
)
async def test_other_google_read_failures_keep_publish_failed_semantics(db_session, error):  # 31
    service, location, review, client = await _happy_path(db_session, uuid.uuid4())
    client.get_review_queue[review.google_review_resource] = [error, error]  # 401 also fails its one refresh-retry

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "PUBLISH_FAILED"
    attempt = await _current(db_session, review.id)
    assert attempt.hold_reason == "PUBLISH_FAILED" and attempt.workflow_status == "PUBLISH_FAILED"


async def test_hold_values_need_no_new_column_they_fit_the_existing_string_column():
    assert max(len(v.value) for v in GmbReviewNotFoundHold) <= 64  # String(64)


# ----------------------------------------------------------------------
# Manual retries of AUTOMATION-origin attempts, and legacy (pre-fix) rows
# ----------------------------------------------------------------------
async def test_a_manual_retry_of_an_automation_attempt_never_escalates_to_persistent(db_session):
    owner_id = uuid.uuid4()
    service, location, review, client = await _happy_path(db_session, owner_id)
    res = review.google_review_resource
    client.get_review_queue[res] = [GoogleReviewReadNotFoundError("nf")] * 3
    await service.automate_review(review_id=review.id, location_id=location.id)  # automation: READ hold

    for _ in range(2):  # the owner retries by hand, twice, both 404
        with pytest.raises(GoogleReviewUnavailableException):
            await service.publish(user_id=owner_id, review_id=review.id)

    attempt = await _current(db_session, review.id)
    assert attempt.origin == "AUTOMATION" and attempt.hold_reason == READ  # not PERSISTENT
    assert attempt.workflow_status == "PUBLISH_FAILED" and attempt.approved_text == _DEFAULT_TEXT
    assert service._generator.calls == 1 and await _attempt_count(db_session, review.id) == 1


async def _legacy_publish_failed_row(db_session, owner_id):
    """The exact shape of the three production rows created BEFORE this fix: an
    AUTOMATION attempt chain that ended `PUBLISH_FAILED` / `hold_reason=PUBLISH_FAILED`
    after an UNTYPED review 404, with the automation cap used up."""
    service, location, review, client = await _happy_path(db_session, owner_id)
    res = review.google_review_resource
    client.get_review_queue[res] = [GoogleResourceNotFoundError("plain 404")] * _MAX_ATTEMPTS
    for _ in range(_MAX_ATTEMPTS):
        result = await service.automate_review(review_id=review.id, location_id=location.id)
        assert result["hold_reason"] == "PUBLISH_FAILED"
    attempt = await _current(db_session, review.id)
    assert (attempt.workflow_status, attempt.hold_reason, attempt.origin) == ("PUBLISH_FAILED", "PUBLISH_FAILED", "AUTOMATION")
    assert await _attempt_count(db_session, review.id) == _MAX_ATTEMPTS
    return service, location, review, client


async def test_legacy_rows_are_excluded_from_the_scanner_and_recover_through_the_owner_publish_route(db_session):
    owner_id = uuid.uuid4()
    service, location, review, client = await _legacy_publish_failed_row(db_session, owner_id)
    generations_before = service._generator.calls
    assert review.id not in await _eligible(db_session, location.id)  # no scanner churn on legacy rows

    outcome = await service.publish(user_id=owner_id, review_id=review.id)  # supported owner "Retry publish"

    assert outcome["reply"]["workflow_status"] == "PUBLISHED"
    assert service._generator.calls == generations_before  # the approved text is reused: no AI
    assert await _attempt_count(db_session, review.id) == _MAX_ATTEMPTS  # no new attempt
    attempt = await _current(db_session, review.id)
    assert attempt.origin == "AUTOMATION" and attempt.approved_by == "AUTOMATION_RULE"  # provenance preserved
    assert attempt.published_text == _DEFAULT_TEXT
    assert client.update_review_reply_call_log[-1] == (review.google_review_resource, _DEFAULT_TEXT)
    rows = (await db_session.scalars(select(GmbReview).where(GmbReview.gmb_location_id == location.id))).all()
    assert len(rows) == 1  # no duplicate review


async def test_legacy_row_recovery_still_runs_the_google_reply_conflict_check(db_session):
    from sendlo_shared.exceptions import ConflictException

    owner_id = uuid.uuid4()
    service, location, review, client = await _legacy_publish_failed_row(db_session, owner_id)
    res = review.google_review_resource
    client.get_review_queue[res] = [{"name": res, "reviewReply": {"comment": "Someone else already replied."}}]
    writes_before = client.update_review_reply_calls

    with pytest.raises(ConflictException):
        await service.publish(user_id=owner_id, review_id=review.id)

    assert client.update_review_reply_calls == writes_before  # never overwrote the foreign reply
    assert (await _current(db_session, review.id)).workflow_status == "CONFLICT"

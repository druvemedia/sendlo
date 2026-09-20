"""GMB-9A FIX-B: the review Content-retention boundary covers the ENTIRE
reply workflow.

Invariant: if `content_retention_expires_at <= now`, the review is
unavailable to get_status / generate / regenerate / edit / approve / publish
— rejected with the same `NotFoundException("Review not found")` a non-owned
or already-deleted review gets, BEFORE any AI call, Google call, or token
refresh, and without mutating anything. The row is deliberately left
physically present (the periodic retention worker owns deletion): the point
is that an expired review's Content and, above all, its Google resource
identifier can never escape to the Google client in the gap between expiry
and the sweep.

`test_expired_publish_never_reaches_google_or_touches_state` is the critical
proof. Helpers are reused from the GMB-5 publish tests.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text

from app.models.gmb_reply_generation_attempt import GmbReplyGenerationAttempt
from app.models.gmb_review import GmbReview
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_review_repository import GmbReviewRepository
from sendlo_shared.exceptions import NotFoundException
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.test_gmb_reply_publishing_service import (
    _approved_review,
    _enabled_location_with_review,
    _make_service,
)

pytestmark = pytest.mark.asyncio

_ATTEMPT_COLUMNS = (
    "attempt", "is_current", "status", "workflow_status", "generated_text", "edited_text", "edited_at",
    "approved_text", "approved_at", "publish_attempted_at", "published_at", "publish_error",
)
_REVIEW_COLUMNS = (
    "comment", "star_rating", "reviewer_display_name", "google_reply_comment", "google_reply_update_time",
    "google_reply_state", "google_policy_violation", "google_review_reply_url", "reply_state",
    "content_retention_expires_at",
)

# Every reply-workflow operation, uniformly callable as op(service, user_id, review_id).
_OPERATIONS = {
    "get_status": lambda s, u, r: s.get_status(user_id=u, review_id=r),
    "generate": lambda s, u, r: s.generate(user_id=u, review_id=r, regenerate=False),
    "regenerate": lambda s, u, r: s.generate(user_id=u, review_id=r, regenerate=True),
    "edit": lambda s, u, r: s.edit(user_id=u, review_id=r, reply_text="Edited by the owner, thank you!"),
    "approve": lambda s, u, r: s.approve(user_id=u, review_id=r),
    "publish": lambda s, u, r: s.publish(user_id=u, review_id=r),
}


async def _expire(db_session, review) -> None:
    review.content_retention_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await db_session.flush()


async def _expire_access_token(db_session, review) -> None:
    """Makes any `get_valid_access_token` call trigger a refresh, so a
    `refresh_calls == 0` assertion genuinely proves the token step was
    never reached (with a fresh token it would be trivially 0)."""
    location = await GmbLocationRepository(db_session).get_by_id(review.gmb_location_id)
    account = await GmbAccountRepository(db_session).get_by_id(location.gmb_account_id)
    account.token_expires_at = datetime.now(timezone.utc) - timedelta(hours=1)
    await db_session.flush()


async def _snapshot(db_session, review_id: uuid.UUID) -> tuple:
    """The persisted (re-read from the database, not the identity map)
    state of the review row and every attempt row for it."""
    attempts = list(
        await db_session.scalars(
            select(GmbReplyGenerationAttempt)
            .where(GmbReplyGenerationAttempt.gmb_review_id == review_id)
            .order_by(GmbReplyGenerationAttempt.attempt)
            .execution_options(populate_existing=True)
        )
    )
    review = await db_session.scalar(
        select(GmbReview).where(GmbReview.id == review_id).execution_options(populate_existing=True)
    )
    return (
        [tuple(getattr(a, c) for c in _ATTEMPT_COLUMNS) for a in attempts],
        tuple(getattr(review, c) for c in _REVIEW_COLUMNS) if review is not None else None,
    )


def _google_calls(client: FakeGoogleBusinessProfileClient) -> dict[str, int]:
    """The Google-facing calls the reply workflow can make: the pre-publish
    review read, the reply write, and an OAuth token refresh. (Seeding a
    location also does a one-off profile read on the same fake — irrelevant
    to the reply workflow, so deliberately not counted here.)"""
    return {
        "get_review": client.get_review_calls,
        "update_review_reply": client.update_review_reply_calls,
        "refresh_token": client.refresh_calls,
    }


async def _generated_review(db_session, owner_id):
    client = FakeGoogleBusinessProfileClient()
    _location, review = await _enabled_location_with_review(db_session, owner_id, client=client)
    service = _make_service(db_session, client=client)
    await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)
    return service, review, client


# ----------------------------------------------------------------------
# 1-2: get_status
# ----------------------------------------------------------------------
async def test_unexpired_get_status_still_works(db_session):
    owner_id = uuid.uuid4()
    service, review, client = await _generated_review(db_session, owner_id)

    outcome = await service.get_status(user_id=owner_id, review_id=review.id)

    assert outcome["status"] == "ready"
    assert outcome["reply"]["workflow_status"] == "GENERATED"
    assert sum(_google_calls(client).values()) == 0


async def test_expired_get_status_is_rejected_without_google_call_or_mutation(db_session):
    owner_id = uuid.uuid4()
    service, review, client = await _generated_review(db_session, owner_id)
    await _expire(db_session, review)
    before = await _snapshot(db_session, review.id)

    with pytest.raises(NotFoundException, match="Review not found"):
        await service.get_status(user_id=owner_id, review_id=review.id)

    assert sum(_google_calls(client).values()) == 0
    assert await _snapshot(db_session, review.id) == before


# ----------------------------------------------------------------------
# 3-5: edit
# ----------------------------------------------------------------------
async def test_unexpired_edit_still_works(db_session):
    owner_id = uuid.uuid4()
    service, review, _client = await _generated_review(db_session, owner_id)

    outcome = await service.edit(user_id=owner_id, review_id=review.id, reply_text="Owner wrote this reply, thanks!")

    assert outcome["reply"]["workflow_status"] == "EDITED"
    assert outcome["reply"]["reply_text"] == "Owner wrote this reply, thanks!"


async def test_expired_edit_is_rejected_and_does_not_mutate_the_attempt(db_session):
    owner_id = uuid.uuid4()
    service, review, client = await _generated_review(db_session, owner_id)
    await _expire(db_session, review)
    before = await _snapshot(db_session, review.id)

    with pytest.raises(NotFoundException, match="Review not found"):
        await service.edit(user_id=owner_id, review_id=review.id, reply_text="Too late to edit this reply!")

    after = await _snapshot(db_session, review.id)
    assert after == before
    assert after[0][0][_ATTEMPT_COLUMNS.index("edited_text")] is None
    assert after[0][0][_ATTEMPT_COLUMNS.index("workflow_status")] == "GENERATED"
    assert sum(_google_calls(client).values()) == 0


# ----------------------------------------------------------------------
# 6-8: approve
# ----------------------------------------------------------------------
async def test_unexpired_approve_still_works(db_session):
    owner_id = uuid.uuid4()
    service, review, _client = await _generated_review(db_session, owner_id)

    outcome = await service.approve(user_id=owner_id, review_id=review.id)

    assert outcome["reply"]["workflow_status"] == "APPROVED"
    assert outcome["reply"]["approved_text"]


async def test_expired_approve_is_rejected_and_does_not_mutate_approval_state(db_session):
    owner_id = uuid.uuid4()
    service, review, client = await _generated_review(db_session, owner_id)
    await _expire(db_session, review)
    before = await _snapshot(db_session, review.id)

    with pytest.raises(NotFoundException, match="Review not found"):
        await service.approve(user_id=owner_id, review_id=review.id)

    after = await _snapshot(db_session, review.id)
    assert after == before
    assert after[0][0][_ATTEMPT_COLUMNS.index("approved_text")] is None
    assert after[0][0][_ATTEMPT_COLUMNS.index("approved_at")] is None
    assert after[0][0][_ATTEMPT_COLUMNS.index("workflow_status")] == "GENERATED"
    assert sum(_google_calls(client).values()) == 0


# ----------------------------------------------------------------------
# 9-13: publish
# ----------------------------------------------------------------------
async def test_unexpired_publish_still_works(db_session):
    owner_id = uuid.uuid4()
    service, review, client = await _approved_review(db_session, owner_id)

    outcome = await service.publish(user_id=owner_id, review_id=review.id)

    assert outcome["reply"]["workflow_status"] == "PUBLISHED"
    assert client.get_review_calls == 1
    assert client.update_review_reply_calls == 1


async def test_token_expiry_setup_really_makes_publish_refresh_the_token(db_session):
    """Control for the critical test below: with an expired access token an
    UNEXPIRED review's publish DOES refresh — so `refresh_calls == 0` on the
    expired review is a real signal, not a vacuous one."""
    owner_id = uuid.uuid4()
    service, review, client = await _approved_review(db_session, owner_id)
    await _expire_access_token(db_session, review)

    await service.publish(user_id=owner_id, review_id=review.id)

    assert client.refresh_calls >= 1


async def test_expired_publish_never_reaches_google_or_touches_state(db_session):
    """THE retention invariant: an approved review whose Content window has
    passed but whose row the sweep has not deleted yet. publish() must
    reject it before anything can call Google — no `reviews.get`, no
    `updateReply`, no token refresh — and leave the workflow row exactly as
    it was. This is what guarantees an expired `google_review_resource`
    can never escape to the Google client."""
    owner_id = uuid.uuid4()
    service, review, client = await _approved_review(db_session, owner_id)
    review_id, resource = review.id, review.google_review_resource
    await _expire_access_token(db_session, review)  # any token use would now force a refresh
    await _expire(db_session, review)  # expires_at = now - 1s; the row stays physically present
    before = await _snapshot(db_session, review_id)
    assert before[0][0][_ATTEMPT_COLUMNS.index("workflow_status")] == "APPROVED"

    with pytest.raises(NotFoundException, match="Review not found"):
        await service.publish(user_id=owner_id, review_id=review_id)

    # Zero Google contact of any kind, for any resource.
    assert _google_calls(client) == {"get_review": 0, "update_review_reply": 0, "refresh_token": 0}
    assert resource not in client.get_review_call_log
    assert client.update_review_reply_call_log == []
    # Workflow + review rows unchanged: still APPROVED, no publish attempt recorded.
    after = await _snapshot(db_session, review_id)
    assert after == before
    assert after[0][0][_ATTEMPT_COLUMNS.index("publish_attempted_at")] is None
    assert after[0][0][_ATTEMPT_COLUMNS.index("published_at")] is None
    assert after[0][0][_ATTEMPT_COLUMNS.index("publish_error")] is None
    # This path deletes nothing: the retention worker owns physical deletion.
    assert await db_session.scalar(text("select count(*) from gmb.gmb_reviews where id = :i"), {"i": review_id}) == 1


# ----------------------------------------------------------------------
# 14-15 (FIX-A regression, restated inside the full matrix) and the whole
# operation set: every op is rejected, mutates nothing, calls no Google.
# ----------------------------------------------------------------------
@pytest.mark.parametrize("operation", list(_OPERATIONS))
async def test_every_reply_operation_rejects_an_expired_review_without_side_effects(db_session, operation):
    owner_id = uuid.uuid4()
    service, review, client = await _approved_review(db_session, owner_id)
    review_id = review.id
    await _expire_access_token(db_session, review)
    await _expire(db_session, review)
    before = await _snapshot(db_session, review_id)
    calls_before = _google_calls(client)

    with pytest.raises(NotFoundException, match="Review not found"):
        await _OPERATIONS[operation](service, owner_id, review_id)

    assert await _snapshot(db_session, review_id) == before
    assert _google_calls(client) == calls_before  # unchanged from the (approve-time) baseline
    assert client.refresh_calls == calls_before["refresh_token"]


@pytest.mark.parametrize("operation", ["generate", "regenerate"])
async def test_expired_review_cannot_generate_or_regenerate(db_session, operation):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    _location, review = await _enabled_location_with_review(db_session, owner_id, client=client)
    service = _make_service(db_session, client=client)
    await _expire(db_session, review)

    with pytest.raises(NotFoundException, match="Review not found"):
        await _OPERATIONS[operation](service, owner_id, review.id)

    assert (await _snapshot(db_session, review.id))[0] == []  # no attempt was created


# ----------------------------------------------------------------------
# 16: physically deleted review stays "not found"
# ----------------------------------------------------------------------
@pytest.mark.parametrize("operation", list(_OPERATIONS))
async def test_physically_deleted_review_remains_not_found(db_session, operation):
    owner_id = uuid.uuid4()
    service, review, client = await _approved_review(db_session, owner_id)
    review_id = review.id
    calls_before = _google_calls(client)
    await _expire(db_session, review)
    assert await GmbReviewRepository(db_session).delete_expired_reviews(now=datetime.now(timezone.utc)) == 1
    db_session.expunge_all()

    with pytest.raises(NotFoundException, match="Review not found"):
        await _OPERATIONS[operation](service, owner_id, review_id)

    assert await db_session.scalar(text("select count(*) from gmb.gmb_reviews where id = :i"), {"i": review_id}) == 0
    assert _google_calls(client) == calls_before


# ----------------------------------------------------------------------
# 17: error convention — expired == non-owned == deleted
# ----------------------------------------------------------------------
@pytest.mark.parametrize("operation", list(_OPERATIONS))
async def test_expired_error_matches_the_non_owned_error_convention(db_session, operation):
    owner_id = uuid.uuid4()
    service, review, _client = await _approved_review(db_session, owner_id)
    review_id = review.id

    with pytest.raises(NotFoundException) as non_owned:
        await _OPERATIONS[operation](service, uuid.uuid4(), review_id)
    await _expire(db_session, review)
    with pytest.raises(NotFoundException) as expired:
        await _OPERATIONS[operation](service, owner_id, review_id)

    assert type(expired.value) is type(non_owned.value)
    assert str(expired.value) == str(non_owned.value) == "Review not found"

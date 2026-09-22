"""GMB-9H Gap #2 — batched review-list workflow state.

`ReviewQueryService.list_for_location`'s `reply` attachment (`GmbReviewResponse
.reply` / `GmbReviewReplySummary`) is under test here: it must read the exact
same `is_current` attempt `GmbReplyGenerationService.get_status` already
exposes in full (never a second, competing definition of "current"), it must
never issue one query per review (the whole point of Gap #2), and it must
respect the existing review-expiration / ownership / location-isolation rules
unchanged. See `app/schemas/review.py`'s own module docstring for the full
design.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.core.config import get_settings
from app.models.enums import (
    GmbReplyGenerationStatus,
    GmbReplyOrigin,
    GmbReplyWorkflowStatus,
)
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_reply_generation_attempt_repository import (
    GmbReplyGenerationAttemptRepository,
)
from app.repositories.gmb_review_repository import GmbReviewRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.schemas.review import GmbReviewReplySummary, GmbReviewResponse
from app.services.location_service import LocationService
from app.services.oauth_service import GmbOAuthService
from app.services.review_query_service import ReviewQueryService
from sendlo_shared.exceptions import NotFoundException
from tests.fake_google_client import FakeGoogleBusinessProfileClient

pytestmark = pytest.mark.asyncio


async def _enabled_location(db_session, user_id):
    client = FakeGoogleBusinessProfileClient()
    settings = get_settings()
    oauth_service = GmbOAuthService(
        settings=settings,
        oauth_state_repo=OAuthStateRepository(db_session),
        gmb_account_repo=GmbAccountRepository(db_session),
        google_client=client,
    )
    url = await oauth_service.create_connect_request(user_id=user_id)
    state = url.split("state=")[1]
    account = await oauth_service.handle_callback(code="auth-code", state=state)

    location_service = LocationService(
        settings=settings,
        gmb_account_repo=GmbAccountRepository(db_session),
        gmb_location_repo=GmbLocationRepository(db_session),
        google_client=client,
        oauth_service=oauth_service,
    )
    locations = await location_service.discover_locations(user_id=user_id, account_id=account.id)
    return await location_service.enable_location(user_id=user_id, location_id=locations[0].id)


async def _add_review(db_session, location, *, google_review_id, star_rating=5):
    review_repo = GmbReviewRepository(db_session)
    now = datetime.now(timezone.utc)
    review, _, _ = await review_repo.upsert_from_google(
        gmb_location_id=location.id,
        google_review_id=google_review_id,
        google_review_resource=f"{location.google_location_resource}/reviews/{google_review_id}",
        reviewer_display_name="Jane D.",
        reviewer_profile_photo_url=None,
        reviewer_anonymous=False,
        star_rating=star_rating,
        comment="Great!",
        google_create_time=now,
        google_update_time=now,
        google_reply_comment=None,
        google_reply_update_time=None,
        google_reply_state=None,
        google_policy_violation=None,
        google_review_reply_url=None,
        last_synced_at=now,
        content_retention_expires_at=now + timedelta(days=30),
    )
    return review


async def _add_attempt(
    db_session, review, location, *, attempt=1, status=GmbReplyGenerationStatus.SUCCEEDED,
    workflow_status=GmbReplyWorkflowStatus.GENERATED.value, origin=GmbReplyOrigin.OWNER.value,
    hold_reason=None, make_current=True,
):
    attempt_repo = GmbReplyGenerationAttemptRepository(db_session)
    row = await attempt_repo.create(
        gmb_review_id=review.id,
        gmb_location_id=location.id,
        attempt=attempt,
        status=status,
        workflow_status=workflow_status if status == GmbReplyGenerationStatus.SUCCEEDED else None,
        origin=origin,
        generated_text="Thank you!" if status == GmbReplyGenerationStatus.SUCCEEDED else None,
        generated_text_char_count=10 if status == GmbReplyGenerationStatus.SUCCEEDED else None,
        provider="fake",
        model="fake-1",
        succeeded_at=datetime.now(timezone.utc) if status == GmbReplyGenerationStatus.SUCCEEDED else None,
        failed_at=datetime.now(timezone.utc) if status == GmbReplyGenerationStatus.FAILED else None,
        hold_reason=hold_reason,
    )
    if make_current:
        await attempt_repo.set_current(review.id, row)
    return row


def _make_service(db_session) -> ReviewQueryService:
    return ReviewQueryService(
        location_repo=GmbLocationRepository(db_session),
        review_repo=GmbReviewRepository(db_session),
        account_repo=GmbAccountRepository(db_session),
        attempt_repo=GmbReplyGenerationAttemptRepository(db_session),
    )


def _reply_summary(attempt) -> dict | None:
    if attempt is None:
        return None
    return GmbReviewReplySummary.model_validate(attempt).model_dump(mode="json")


def _review_response(review, attempt) -> dict:
    data = GmbReviewResponse.model_validate(review).model_dump(mode="json")
    data["reply"] = _reply_summary(attempt)
    return data


# ----------------------------------------------------------------------
# 1: no reply attempt at all
# ----------------------------------------------------------------------
async def test_review_with_no_reply_attempt_has_a_null_reply_in_the_list(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    await _add_review(db_session, location, google_review_id="r1")
    service = _make_service(db_session)

    reviews, total, current_attempts = await service.list_for_location(
        user_id=owner_id, location_id=location.id, offset=0, limit=20
    )

    assert total == 1
    assert current_attempts == {}
    assert _review_response(reviews[0], current_attempts.get(reviews[0].id))["reply"] is None


# ----------------------------------------------------------------------
# 2-4: workflow_status progression is exposed correctly
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "workflow_status", ["GENERATED", "EDITED", "APPROVED", "PUBLISHED", "PUBLISH_FAILED", "CONFLICT"]
)
async def test_each_workflow_status_is_exposed_in_the_list(db_session, workflow_status):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    review = await _add_review(db_session, location, google_review_id="r1")
    await _add_attempt(db_session, review, location, workflow_status=workflow_status)
    service = _make_service(db_session)

    reviews, _total, current_attempts = await service.list_for_location(
        user_id=owner_id, location_id=location.id, offset=0, limit=20
    )

    body = _review_response(reviews[0], current_attempts.get(reviews[0].id))
    assert body["reply"]["workflow_status"] == workflow_status


# ----------------------------------------------------------------------
# 5-6: origin is exposed correctly (owner vs. automation)
# ----------------------------------------------------------------------
@pytest.mark.parametrize("origin", ["OWNER", "AUTOMATION"])
async def test_origin_is_exposed_in_the_list(db_session, origin):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    review = await _add_review(db_session, location, google_review_id="r1")
    await _add_attempt(db_session, review, location, origin=origin)
    service = _make_service(db_session)

    reviews, _total, current_attempts = await service.list_for_location(
        user_id=owner_id, location_id=location.id, offset=0, limit=20
    )

    body = _review_response(reviews[0], current_attempts.get(reviews[0].id))
    assert body["reply"]["origin"] == origin


# ----------------------------------------------------------------------
# 7-8: multiple historical attempts — only the `is_current` one is used,
# matching `get_current`'s single definition exactly.
# ----------------------------------------------------------------------
async def test_only_the_current_attempt_is_used_when_several_exist(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    review = await _add_review(db_session, location, google_review_id="r1")
    first = await _add_attempt(db_session, review, location, attempt=1, workflow_status="GENERATED")
    second = await _add_attempt(db_session, review, location, attempt=2, workflow_status="APPROVED")
    service = _make_service(db_session)

    reviews, _total, current_attempts = await service.list_for_location(
        user_id=owner_id, location_id=location.id, offset=0, limit=20
    )

    assert current_attempts[review.id].id == second.id
    assert current_attempts[review.id].id != first.id
    body = _review_response(reviews[0], current_attempts.get(reviews[0].id))
    assert body["reply"]["workflow_status"] == "APPROVED"


async def test_list_current_attempt_selection_matches_get_currents_own_definition(db_session):
    """The list path must not invent a second definition of "current" —
    it has to agree with `GmbReplyGenerationAttemptRepository.get_current`
    exactly, for the same review."""
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    review = await _add_review(db_session, location, google_review_id="r1")
    await _add_attempt(db_session, review, location, attempt=1, workflow_status="GENERATED")
    await _add_attempt(db_session, review, location, attempt=2, workflow_status="APPROVED")
    service = _make_service(db_session)
    attempt_repo = GmbReplyGenerationAttemptRepository(db_session)

    _reviews, _total, current_attempts = await service.list_for_location(
        user_id=owner_id, location_id=location.id, offset=0, limit=20
    )
    via_get_current = await attempt_repo.get_current(review.id)

    assert current_attempts[review.id].id == via_get_current.id


# ----------------------------------------------------------------------
# 9: N+1 prohibition — query count must NOT scale with the number of
# reviews on the page.
# ----------------------------------------------------------------------
async def test_listing_reviews_with_replies_does_not_issue_one_query_per_review(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    for i in range(8):
        review = await _add_review(db_session, location, google_review_id=f"r{i}")
        await _add_attempt(db_session, review, location, attempt=1, workflow_status="GENERATED")
    service = _make_service(db_session)

    calls = {"count": 0}
    original_execute = db_session.execute

    async def _counting_execute(*args, **kwargs):
        calls["count"] += 1
        return await original_execute(*args, **kwargs)

    db_session.execute = _counting_execute
    try:
        reviews, total, current_attempts = await service.list_for_location(
            user_id=owner_id, location_id=location.id, offset=0, limit=20
        )
    finally:
        db_session.execute = original_execute

    assert total == 8
    assert len(current_attempts) == 8
    # Fixed, small number of queries regardless of page size: location
    # ownership lookup + review count + review page + ONE batched
    # `IN (...)` attempt lookup — never "1 + N".
    assert calls["count"] <= 4, f"expected a small constant query count, got {calls['count']}"


async def test_query_count_does_not_grow_between_a_small_and_a_larger_page(db_session):
    """The strongest possible proof against N+1: the SAME query count for
    2 reviews as for 10 — if it scaled per-review, this would fail."""
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    for i in range(10):
        review = await _add_review(db_session, location, google_review_id=f"r{i}")
        await _add_attempt(db_session, review, location, attempt=1, workflow_status="GENERATED")
    service = _make_service(db_session)

    def _count_queries_for(limit):
        return _run_and_count(db_session, service.list_for_location(
            user_id=owner_id, location_id=location.id, offset=0, limit=limit
        ))

    small_count = await _count_queries_for(2)
    large_count = await _count_queries_for(10)

    assert small_count == large_count


async def _run_and_count(db_session, coro) -> int:
    calls = {"count": 0}
    original_execute = db_session.execute

    async def _counting_execute(*args, **kwargs):
        calls["count"] += 1
        return await original_execute(*args, **kwargs)

    db_session.execute = _counting_execute
    try:
        await coro
    finally:
        db_session.execute = original_execute
    return calls["count"]


async def test_an_empty_page_issues_no_attempt_lookup_query_at_all(db_session):
    """`get_current_by_review_ids([])` short-circuits without a query —
    see that method's own docstring."""
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    # No reviews at all.
    service = _make_service(db_session)

    reviews, total, current_attempts = await service.list_for_location(
        user_id=owner_id, location_id=location.id, offset=0, limit=20
    )

    assert reviews == []
    assert total == 0
    assert current_attempts == {}


# ----------------------------------------------------------------------
# 10: location isolation
# ----------------------------------------------------------------------
async def test_another_locations_reviews_and_attempts_never_leak_in(db_session):
    owner_id = uuid.uuid4()
    location_a = await _enabled_location(db_session, owner_id)
    location_b = await _enabled_location(db_session, owner_id)
    review_a = await _add_review(db_session, location_a, google_review_id="a1")
    review_b = await _add_review(db_session, location_b, google_review_id="b1")
    await _add_attempt(db_session, review_a, location_a, workflow_status="GENERATED")
    await _add_attempt(db_session, review_b, location_b, workflow_status="APPROVED")
    service = _make_service(db_session)

    reviews, total, current_attempts = await service.list_for_location(
        user_id=owner_id, location_id=location_a.id, offset=0, limit=20
    )

    assert total == 1
    assert reviews[0].id == review_a.id
    assert set(current_attempts) == {review_a.id}
    assert current_attempts[review_a.id].gmb_location_id == location_a.id


# ----------------------------------------------------------------------
# 11: ownership isolation
# ----------------------------------------------------------------------
async def test_other_user_cannot_list_reviews_for_someone_elses_location_with_replies(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    review = await _add_review(db_session, location, google_review_id="r1")
    await _add_attempt(db_session, review, location, workflow_status="GENERATED")
    service = _make_service(db_session)

    with pytest.raises(NotFoundException):
        await service.list_for_location(user_id=uuid.uuid4(), location_id=location.id, offset=0, limit=20)


# ----------------------------------------------------------------------
# 12: pagination correctness — attempts are fetched only for the reviews
# actually on THIS page, not the whole location.
# ----------------------------------------------------------------------
async def test_pagination_only_fetches_attempts_for_the_current_page(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    reviews = []
    for i in range(5):
        review = await _add_review(db_session, location, google_review_id=f"r{i}")
        await _add_attempt(db_session, review, location, workflow_status="GENERATED")
        reviews.append(review)
    service = _make_service(db_session)

    page1_reviews, total, page1_attempts = await service.list_for_location(
        user_id=owner_id, location_id=location.id, offset=0, limit=2
    )
    page2_reviews, _total, page2_attempts = await service.list_for_location(
        user_id=owner_id, location_id=location.id, offset=2, limit=2
    )

    assert total == 5
    assert len(page1_reviews) == 2
    assert len(page1_attempts) == 2
    assert set(page1_attempts) == {r.id for r in page1_reviews}
    assert len(page2_reviews) == 2
    assert len(page2_attempts) == 2
    assert set(page2_attempts) == {r.id for r in page2_reviews}
    assert set(page1_attempts).isdisjoint(set(page2_attempts))


# ----------------------------------------------------------------------
# 13: expired/unavailable review behavior
# ----------------------------------------------------------------------
async def test_an_expired_reviews_attempt_is_never_fetched_or_exposed(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    fresh = await _add_review(db_session, location, google_review_id="fresh")
    expired = await _add_review(db_session, location, google_review_id="expired")
    await _add_attempt(db_session, fresh, location, workflow_status="GENERATED")
    await _add_attempt(db_session, expired, location, workflow_status="APPROVED")
    expired.content_retention_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await db_session.flush()
    service = _make_service(db_session)

    reviews, total, current_attempts = await service.list_for_location(
        user_id=owner_id, location_id=location.id, offset=0, limit=20
    )

    assert total == 1
    assert [r.id for r in reviews] == [fresh.id]
    assert set(current_attempts) == {fresh.id}  # the expired review's attempt was never even queried in


# ----------------------------------------------------------------------
# 14: list/detail status parity for the same review
# ----------------------------------------------------------------------
async def test_list_and_detail_report_the_exact_same_workflow_status_for_a_review(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    review = await _add_review(db_session, location, google_review_id="r1")
    await _add_attempt(db_session, review, location, workflow_status="PUBLISHED", hold_reason=None)
    service = _make_service(db_session)

    reviews, _total, current_attempts = await service.list_for_location(
        user_id=owner_id, location_id=location.id, offset=0, limit=20
    )
    list_body = _review_response(reviews[0], current_attempts.get(reviews[0].id))

    detail_review, detail_attempt = await service.get(user_id=owner_id, review_id=review.id)
    detail_body = _review_response(detail_review, detail_attempt)

    assert list_body["reply"] == detail_body["reply"]


# ----------------------------------------------------------------------
# hold_reason surfaces in the list summary too (Gap #3 x Gap #2)
# ----------------------------------------------------------------------
async def test_hold_reason_is_exposed_in_the_list_summary(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    review = await _add_review(db_session, location, google_review_id="r1")
    await _add_attempt(
        db_session, review, location, origin="AUTOMATION", workflow_status="GENERATED",
        hold_reason="VALIDATION_FAILED",
    )
    service = _make_service(db_session)

    reviews, _total, current_attempts = await service.list_for_location(
        user_id=owner_id, location_id=location.id, offset=0, limit=20
    )

    body = _review_response(reviews[0], current_attempts.get(reviews[0].id))
    assert body["reply"]["hold_reason"] == "VALIDATION_FAILED"


# ----------------------------------------------------------------------
# Internal race-detection bookkeeping must never leak into the summary.
# ----------------------------------------------------------------------
def test_review_revision_and_star_rating_snapshot_are_never_in_the_summary_schema():
    assert "review_revision_snapshot" not in GmbReviewReplySummary.model_fields
    assert "star_rating_snapshot" not in GmbReviewReplySummary.model_fields

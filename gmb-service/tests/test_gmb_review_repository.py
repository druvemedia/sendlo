"""Repository-level tests for `GmbReviewRepository` — the idempotency
anchor (`UNIQUE(gmb_location_id, google_review_id)`) and the content-
retention purge, both load-bearing for Phase 2's correctness and Google
policy compliance respectively.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.models.gmb_review import GmbReview
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_review_repository import GmbReviewRepository

pytestmark = pytest.mark.asyncio


async def _create_location(session: AsyncSession) -> uuid.UUID:
    """Every `gmb_reviews` row has a real FK to `gmb_locations` — these
    tests exercise the review repository in isolation, but still need a
    genuine location row for that constraint, not just a random UUID.
    """
    account_repo = GmbAccountRepository(session)
    location_repo = GmbLocationRepository(session)
    account = await account_repo.upsert_by_google_user_id(
        user_id=uuid.uuid4(),
        google_user_id=f"google-{uuid.uuid4().hex[:8]}",
        access_token="fake-token",
        refresh_token="fake-refresh",
        token_expires_at=None,
        scope=None,
        email=None,
    )
    now = datetime.now(timezone.utc)
    location = await location_repo.upsert(
        gmb_account_id=account.id,
        google_account_resource="accounts/1",
        google_location_resource=f"accounts/1/locations/{uuid.uuid4().hex[:8]}",
        display_name="Test Location",
        address=None,
        is_verified=None,
        synced_at=now,
        content_expires_at=now + timedelta(days=30),
    )
    return location.id


def _fields(**overrides) -> dict:
    now = datetime.now(timezone.utc)
    base = {
        "google_review_resource": "accounts/1/locations/2/reviews/rev-1",
        "reviewer_display_name": "Jane D.",
        "reviewer_profile_photo_url": None,
        "reviewer_anonymous": False,
        "star_rating": 5,
        "comment": "Great service!",
        "google_create_time": now,
        "google_reply_comment": None,
        "google_reply_update_time": None,
        "google_reply_state": None,
        "google_policy_violation": None,
        "google_review_reply_url": None,
        "last_synced_at": now,
        "content_retention_expires_at": now + timedelta(days=30),
    }
    base.update(overrides)
    return base


async def test_upsert_new_review(db_session):
    location_id = await _create_location(db_session)
    repo = GmbReviewRepository(db_session)
    now = datetime.now(timezone.utc)

    review, is_new, changed = await repo.upsert_from_google(
        gmb_location_id=location_id, google_review_id="rev-1", google_update_time=now, **_fields()
    )

    assert is_new is True
    assert changed is True
    assert review.comment == "Great service!"


async def test_upsert_same_update_time_is_unchanged(db_session):
    location_id = await _create_location(db_session)
    repo = GmbReviewRepository(db_session)
    now = datetime.now(timezone.utc)
    await repo.upsert_from_google(gmb_location_id=location_id, google_review_id="rev-1", google_update_time=now, **_fields())

    _, is_new, changed = await repo.upsert_from_google(
        gmb_location_id=location_id, google_review_id="rev-1", google_update_time=now, **_fields(comment="Great service!")
    )

    assert is_new is False
    assert changed is False


async def test_upsert_different_update_time_is_changed(db_session):
    location_id = await _create_location(db_session)
    repo = GmbReviewRepository(db_session)
    now = datetime.now(timezone.utc)
    await repo.upsert_from_google(gmb_location_id=location_id, google_review_id="rev-1", google_update_time=now, **_fields())

    later = now + timedelta(hours=1)
    _, is_new, changed = await repo.upsert_from_google(
        gmb_location_id=location_id, google_review_id="rev-1", google_update_time=later, **_fields(comment="Edited")
    )

    assert is_new is False
    assert changed is True


async def test_unique_constraint_prevents_duplicate_rows(db_session):
    location_id = await _create_location(db_session)
    repo = GmbReviewRepository(db_session)
    now = datetime.now(timezone.utc)

    for _ in range(3):
        await repo.upsert_from_google(
            gmb_location_id=location_id, google_review_id="rev-1", google_update_time=now, **_fields()
        )

    count = await db_session.scalar(
        text("SELECT COUNT(*) FROM gmb.gmb_reviews WHERE gmb_location_id = :loc AND google_review_id = 'rev-1'"),
        {"loc": location_id},
    )
    assert count == 1


async def test_concurrent_insert_race_is_reconciled_not_crashed():
    """Two independent sessions racing to insert the SAME (location,
    google_review_id) for the first time — the loser must recover via the
    IntegrityError-catch path in `upsert_from_google`, not crash. Uses two
    genuinely independent engines/sessions (not the shared `db_session`
    fixture's single outer transaction), same technique as instagram-
    service's `test_concurrent_connect_attempts_for_same_account_only_one_succeeds`.
    Not parametrized with `db_session` (this test needs a *committed*
    location visible across independent connections, which an
    uncommitted, rolled-back-at-teardown fixture transaction can't provide).
    """
    google_review_id = f"rev-race-{uuid.uuid4().hex[:8]}"
    now = datetime.now(timezone.utc)
    engine = create_async_engine(get_settings().database_url)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)

    async with session_factory() as setup_session:
        location_id = await _create_location(setup_session)
        account_id = (
            await setup_session.get(GmbLocation, location_id)
        ).gmb_account_id
        await setup_session.commit()

    async def _upsert(comment: str):
        async with session_factory() as session:
            try:
                repo = GmbReviewRepository(session)
                result = await repo.upsert_from_google(
                    gmb_location_id=location_id,
                    google_review_id=google_review_id,
                    google_update_time=now,
                    **_fields(comment=comment),
                )
                await session.commit()
                return result
            except Exception:
                await session.rollback()
                raise

    try:
        results = await asyncio.gather(_upsert("first"), _upsert("second"), return_exceptions=True)
        successes = [r for r in results if not isinstance(r, BaseException)]
        assert len(successes) == 2  # both succeed: one insert, one reconciled update — neither crashes

        async with session_factory() as cleanup:
            count = await cleanup.scalar(
                text(
                    "SELECT COUNT(*) FROM gmb.gmb_reviews WHERE gmb_location_id = :loc AND google_review_id = :rid"
                ),
                {"loc": location_id, "rid": google_review_id},
            )
            assert count == 1
    finally:
        async with session_factory() as cleanup:
            await cleanup.execute(
                delete(GmbReview).where(GmbReview.gmb_location_id == location_id, GmbReview.google_review_id == google_review_id)
            )
            await cleanup.execute(delete(GmbLocation).where(GmbLocation.id == location_id))
            await cleanup.execute(delete(GmbAccount).where(GmbAccount.id == account_id))
            await cleanup.commit()
        await engine.dispose()


async def test_delete_expired_reviews_deletes_the_whole_row(db_session):
    """Per the Google Business Profile API content-retention compliance
    review: nearly every column on `GmbReview` is Content (the policy
    defines Content as "any content provided through the Business Profile
    APIs," with no exemption for identifiers/ratings/timestamps/status
    fields) — so an expired review's entire row is deleted, not just its
    text fields nulled.
    """
    location_id = await _create_location(db_session)
    repo = GmbReviewRepository(db_session)
    now = datetime.now(timezone.utc)
    await repo.upsert_from_google(
        gmb_location_id=location_id,
        google_review_id="rev-1",
        google_update_time=now,
        **_fields(content_retention_expires_at=now - timedelta(seconds=1)),  # already expired
    )

    deleted_count = await repo.delete_expired_reviews(now=now)

    assert deleted_count == 1
    reloaded = await repo.get_by_location_and_google_id(location_id, "rev-1")
    assert reloaded is None


async def test_delete_expired_reviews_skips_unexpired_rows(db_session):
    location_id = await _create_location(db_session)
    repo = GmbReviewRepository(db_session)
    now = datetime.now(timezone.utc)
    await repo.upsert_from_google(
        gmb_location_id=location_id,
        google_review_id="rev-1",
        google_update_time=now,
        **_fields(content_retention_expires_at=now + timedelta(days=30)),  # not expired
    )

    deleted_count = await repo.delete_expired_reviews(now=now)

    assert deleted_count == 0
    reloaded = await repo.get_by_location_and_google_id(location_id, "rev-1")
    assert reloaded is not None
    assert reloaded.comment == "Great service!"


async def test_delete_expired_reviews_is_idempotent(db_session):
    location_id = await _create_location(db_session)
    repo = GmbReviewRepository(db_session)
    now = datetime.now(timezone.utc)
    await repo.upsert_from_google(
        gmb_location_id=location_id,
        google_review_id="rev-1",
        google_update_time=now,
        **_fields(content_retention_expires_at=now - timedelta(seconds=1)),
    )

    first_pass = await repo.delete_expired_reviews(now=now)
    second_pass = await repo.delete_expired_reviews(now=now)

    assert first_pass == 1
    assert second_pass == 0  # nothing left to delete


async def test_resync_after_deletion_is_treated_as_a_new_review(db_session):
    """The accepted, policy-driven trade-off: a review deleted under
    retention is indistinguishable from one never synced before. If
    Google still returns it on a later sync, it comes back as
    `is_new=True` — see `GmbReview`'s module docstring's Phase 5/6 note.
    """
    location_id = await _create_location(db_session)
    repo = GmbReviewRepository(db_session)
    now = datetime.now(timezone.utc)
    await repo.upsert_from_google(
        gmb_location_id=location_id,
        google_review_id="rev-1",
        google_update_time=now,
        **_fields(content_retention_expires_at=now - timedelta(seconds=1)),
    )
    await repo.delete_expired_reviews(now=now)

    later = now + timedelta(hours=1)
    review, is_new, changed = await repo.upsert_from_google(
        gmb_location_id=location_id,
        google_review_id="rev-1",
        google_update_time=later,
        **_fields(comment="Still great!", content_retention_expires_at=later + timedelta(days=30)),
    )

    assert is_new is True
    assert changed is True
    assert review.comment == "Still great!"

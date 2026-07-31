"""Integration tests for `InstagramAccountRepository`, run against the real (migrated) `instagram` schema."""

import uuid

import pytest

from app.repositories.instagram_account_repository import InstagramAccountRepository

pytestmark = pytest.mark.asyncio


async def test_upsert_creates_then_updates_same_row(db_session):
    repo = InstagramAccountRepository(db_session)
    user_id = uuid.uuid4()

    created = await repo.upsert_by_instagram_user_id(
        user_id=user_id,
        instagram_user_id="ig-123",
        access_token="token-v1",
        username="creator_v1",
    )

    updated = await repo.upsert_by_instagram_user_id(
        user_id=user_id,
        instagram_user_id="ig-123",
        access_token="token-v2",
        username="creator_v2",
        name="Creator V2",
        profile_picture_url="https://example.com/pic.jpg",
        followers_count=100,
        media_count=10,
        biography="bio",
        website="https://example.com",
    )

    assert updated.id == created.id
    assert updated.access_token == "token-v2"
    assert updated.username == "creator_v2"
    assert updated.name == "Creator V2"
    assert updated.profile_picture_url == "https://example.com/pic.jpg"
    assert updated.followers_count == 100
    assert updated.media_count == 10
    assert updated.biography == "bio"
    assert updated.website == "https://example.com"


async def test_get_connected_by_instagram_user_id_ignores_disconnected_accounts(db_session):
    repo = InstagramAccountRepository(db_session)
    account = await repo.upsert_by_instagram_user_id(
        user_id=uuid.uuid4(),
        instagram_user_id="ig-456",
        access_token="token",
    )

    assert await repo.get_connected_by_instagram_user_id("ig-456") is not None

    await repo.disconnect(account)

    assert await repo.get_connected_by_instagram_user_id("ig-456") is None


async def test_list_for_user_returns_only_that_users_accounts(db_session):
    repo = InstagramAccountRepository(db_session)
    user_id = uuid.uuid4()
    other_user_id = uuid.uuid4()

    await repo.upsert_by_instagram_user_id(
        user_id=user_id,
        instagram_user_id="ig-a",
        access_token="token",
    )
    await repo.upsert_by_instagram_user_id(
        user_id=other_user_id,
        instagram_user_id="ig-b",
        access_token="token",
    )

    accounts = await repo.list_for_user(user_id)
    assert {a.instagram_user_id for a in accounts} == {"ig-a"}


async def test_get_by_token_expiring_before_returns_only_due_connected_accounts(db_session):
    from datetime import datetime, timedelta, timezone

    repo = InstagramAccountRepository(db_session)
    now = datetime.now(timezone.utc)

    due = await repo.upsert_by_instagram_user_id(
        user_id=uuid.uuid4(), instagram_user_id="ig-due", access_token="token"
    )
    due.token_expires_at = now + timedelta(days=1)

    not_due = await repo.upsert_by_instagram_user_id(
        user_id=uuid.uuid4(), instagram_user_id="ig-not-due", access_token="token"
    )
    not_due.token_expires_at = now + timedelta(days=30)

    disconnected_due = await repo.upsert_by_instagram_user_id(
        user_id=uuid.uuid4(), instagram_user_id="ig-disconnected", access_token="token"
    )
    disconnected_due.token_expires_at = now + timedelta(days=1)
    await repo.disconnect(disconnected_due)

    await db_session.flush()

    results = await repo.get_by_token_expiring_before(now + timedelta(days=10))

    assert {a.instagram_user_id for a in results} == {"ig-due"}


async def test_get_by_profile_refresh_due_returns_never_refreshed_and_stale_connected_accounts(db_session):
    from datetime import datetime, timedelta, timezone

    repo = InstagramAccountRepository(db_session)
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=24)

    never_refreshed = await repo.upsert_by_instagram_user_id(
        user_id=uuid.uuid4(), instagram_user_id="ig-never", access_token="token"
    )
    assert never_refreshed.profile_refreshed_at is None

    stale = await repo.upsert_by_instagram_user_id(
        user_id=uuid.uuid4(), instagram_user_id="ig-stale", access_token="token"
    )
    stale.profile_refreshed_at = now - timedelta(hours=48)

    fresh = await repo.upsert_by_instagram_user_id(
        user_id=uuid.uuid4(), instagram_user_id="ig-fresh", access_token="token"
    )
    fresh.profile_refreshed_at = now - timedelta(hours=1)

    disconnected_stale = await repo.upsert_by_instagram_user_id(
        user_id=uuid.uuid4(), instagram_user_id="ig-disconnected-stale", access_token="token"
    )
    disconnected_stale.profile_refreshed_at = now - timedelta(hours=48)
    await repo.disconnect(disconnected_stale)

    await db_session.flush()

    result_ids = {a.instagram_user_id for a in await repo.get_by_profile_refresh_due(cutoff)}

    # Not an exact-set assertion: unlike `token_expires_at` (already
    # populated with real future values for every existing account),
    # `profile_refreshed_at` is a brand-new column — every pre-existing
    # account in a real dev/prod DB also has it NULL, and would also match
    # "due". Assert membership instead of exclusivity.
    assert {"ig-never", "ig-stale"}.issubset(result_ids)
    assert "ig-fresh" not in result_ids
    assert "ig-disconnected-stale" not in result_ids

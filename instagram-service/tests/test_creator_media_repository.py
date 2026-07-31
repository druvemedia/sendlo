"""Integration tests for `CreatorMediaRepository`, against the real
(migrated) `instagram` schema.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.repositories.creator_media_repository import CreatorMediaRepository

pytestmark = pytest.mark.asyncio


def _uid(label: str) -> str:
    """`platform_media_id` has a real, table-wide unique constraint
    (mirroring Meta's actual globally unique media ids) — a flat literal
    like "media-1" can collide with a real committed row from an unrelated
    test file (confirmed: this happened the first time these tests used
    flat literals).
    """
    return f"{label}-{uuid.uuid4().hex[:10]}"


async def test_upsert_creates_then_updates_same_row(db_session):
    repo = CreatorMediaRepository(db_session)
    creator_id = uuid.uuid4()
    account_id = uuid.uuid4()
    media_id = _uid("media")

    created = await repo.upsert_by_platform_media_id(
        creator_id=creator_id,
        instagram_account_id=account_id,
        platform_media_id=media_id,
        caption="v1 caption",
        like_count=1,
    )

    updated = await repo.upsert_by_platform_media_id(
        creator_id=creator_id,
        instagram_account_id=account_id,
        platform_media_id=media_id,
        caption="v2 caption",
        like_count=2,
    )

    assert updated.id == created.id
    assert updated.caption == "v2 caption"
    assert updated.like_count == 2


async def test_existing_platform_media_ids_returns_only_stored_ones(db_session):
    repo = CreatorMediaRepository(db_session)
    creator_id = uuid.uuid4()
    account_id = uuid.uuid4()
    media_a, media_b, media_never_synced = _uid("media"), _uid("media"), _uid("media")

    await repo.upsert_by_platform_media_id(
        creator_id=creator_id, instagram_account_id=account_id, platform_media_id=media_a
    )
    await repo.upsert_by_platform_media_id(
        creator_id=creator_id, instagram_account_id=account_id, platform_media_id=media_b
    )

    result = await repo.existing_platform_media_ids([media_a, media_b, media_never_synced])

    assert result == {media_a, media_b}


async def test_existing_platform_media_ids_empty_input_returns_empty_set(db_session):
    repo = CreatorMediaRepository(db_session)
    assert await repo.existing_platform_media_ids([]) == set()


async def test_list_for_account_orders_newest_first_and_scopes_to_account(db_session):
    repo = CreatorMediaRepository(db_session)
    creator_id = uuid.uuid4()
    account_id = uuid.uuid4()
    other_account_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    older_id, newer_id, other_account_media_id = _uid("media"), _uid("media"), _uid("media")

    older = await repo.upsert_by_platform_media_id(
        creator_id=creator_id, instagram_account_id=account_id, platform_media_id=older_id
    )
    older.posted_at = now - timedelta(days=2)

    newer = await repo.upsert_by_platform_media_id(
        creator_id=creator_id, instagram_account_id=account_id, platform_media_id=newer_id
    )
    newer.posted_at = now - timedelta(days=1)

    await repo.upsert_by_platform_media_id(
        creator_id=creator_id, instagram_account_id=other_account_id, platform_media_id=other_account_media_id
    )

    await db_session.flush()

    results = await repo.list_for_account(account_id)

    assert [m.platform_media_id for m in results] == [newer_id, older_id]


async def test_count_for_account_matches_list_length(db_session):
    repo = CreatorMediaRepository(db_session)
    creator_id = uuid.uuid4()
    account_id = uuid.uuid4()

    await repo.upsert_by_platform_media_id(
        creator_id=creator_id, instagram_account_id=account_id, platform_media_id=_uid("media")
    )
    await repo.upsert_by_platform_media_id(
        creator_id=creator_id, instagram_account_id=account_id, platform_media_id=_uid("media")
    )

    assert await repo.count_for_account(account_id) == 2


async def test_get_latest_for_account_returns_most_recently_posted(db_session):
    repo = CreatorMediaRepository(db_session)
    creator_id = uuid.uuid4()
    account_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    older_id, newer_id = _uid("media"), _uid("media")

    older = await repo.upsert_by_platform_media_id(
        creator_id=creator_id, instagram_account_id=account_id, platform_media_id=older_id
    )
    older.posted_at = now - timedelta(days=5)

    newer = await repo.upsert_by_platform_media_id(
        creator_id=creator_id, instagram_account_id=account_id, platform_media_id=newer_id
    )
    newer.posted_at = now - timedelta(hours=1)

    await db_session.flush()

    latest = await repo.get_latest_for_account(account_id)

    assert latest.platform_media_id == newer_id

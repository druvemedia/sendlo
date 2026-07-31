"""Integration tests for `AutomationRepository`, run against the real (migrated) `automation` schema."""

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from app.models.enums import MediaScope
from app.repositories.automation_repository import AutomationRepository
from sendlo_shared.validators import normalize_keyword

pytestmark = pytest.mark.asyncio


async def test_create_and_list_for_user(db_session):
    repo = AutomationRepository(db_session)
    user_id = uuid.uuid4()
    account_id = uuid.uuid4()

    await repo.create(
        user_id=user_id,
        instagram_account_id=account_id,
        keyword="Link",
        normalized_keyword=normalize_keyword("Link"),
        message_template="Here's your guide!",
        link="https://sendlo.app/guide",
    )

    automations = await repo.list_for_user(user_id)
    assert len(automations) == 1
    assert automations[0].normalized_keyword == "link"


async def test_duplicate_active_keyword_on_same_account_is_rejected(db_session):
    repo = AutomationRepository(db_session)
    user_id = uuid.uuid4()
    account_id = uuid.uuid4()

    await repo.create(
        user_id=user_id,
        instagram_account_id=account_id,
        keyword="link",
        normalized_keyword=normalize_keyword("link"),
        message_template="first",
    )

    with pytest.raises(IntegrityError):
        await repo.create(
            user_id=user_id,
            instagram_account_id=account_id,
            keyword="LINK",
            normalized_keyword=normalize_keyword("LINK"),
            message_template="second",
        )


async def test_soft_deleted_keyword_can_be_reused(db_session):
    repo = AutomationRepository(db_session)
    user_id = uuid.uuid4()
    account_id = uuid.uuid4()

    first = await repo.create(
        user_id=user_id,
        instagram_account_id=account_id,
        keyword="link",
        normalized_keyword=normalize_keyword("link"),
        message_template="first",
    )
    await repo.soft_delete(first)

    # Should not raise: the active-only unique index ignores soft-deleted rows.
    second = await repo.create(
        user_id=user_id,
        instagram_account_id=account_id,
        keyword="link",
        normalized_keyword=normalize_keyword("link"),
        message_template="second",
    )
    assert second.id != first.id


async def test_concurrent_update_raises_stale_data_error(db_session):
    """Simulates two concurrent editors: a raw UPDATE bumps the row's version
    behind the repository's back, so the in-memory object's flush should be
    rejected rather than silently overwriting the concurrent change.
    """
    repo = AutomationRepository(db_session)
    automation = await repo.create(
        user_id=uuid.uuid4(),
        instagram_account_id=uuid.uuid4(),
        keyword="link",
        normalized_keyword=normalize_keyword("link"),
        message_template="original",
    )

    await db_session.execute(
        text(
            "UPDATE automation.automations SET version = version + 1, "
            "message_template = 'edited elsewhere' WHERE id = :id"
        ),
        {"id": automation.id},
    )

    automation.message_template = "my edit"
    with pytest.raises(StaleDataError):
        await db_session.flush()


async def test_same_keyword_reusable_across_different_specific_media(db_session):
    repo = AutomationRepository(db_session)
    user_id = uuid.uuid4()
    account_id = uuid.uuid4()

    # Should not raise: the SPECIFIC_MEDIA unique index is scoped per media_id,
    # so the same keyword on two different pieces of media is not a conflict.
    first = await repo.create(
        user_id=user_id,
        instagram_account_id=account_id,
        keyword="guide",
        normalized_keyword=normalize_keyword("guide"),
        message_template="first",
        instagram_media_id="media-A",
        media_scope=MediaScope.SPECIFIC_MEDIA,
    )
    second = await repo.create(
        user_id=user_id,
        instagram_account_id=account_id,
        keyword="guide",
        normalized_keyword=normalize_keyword("guide"),
        message_template="second",
        instagram_media_id="media-B",
        media_scope=MediaScope.SPECIFIC_MEDIA,
    )
    assert first.id != second.id


async def test_duplicate_keyword_on_same_specific_media_is_rejected(db_session):
    repo = AutomationRepository(db_session)
    user_id = uuid.uuid4()
    account_id = uuid.uuid4()

    await repo.create(
        user_id=user_id,
        instagram_account_id=account_id,
        keyword="guide",
        normalized_keyword=normalize_keyword("guide"),
        message_template="first",
        instagram_media_id="media-A",
        media_scope=MediaScope.SPECIFIC_MEDIA,
    )

    with pytest.raises(IntegrityError):
        await repo.create(
            user_id=user_id,
            instagram_account_id=account_id,
            keyword="guide",
            normalized_keyword=normalize_keyword("guide"),
            message_template="second",
            instagram_media_id="media-A",
            media_scope=MediaScope.SPECIFIC_MEDIA,
        )


async def test_specific_media_and_all_media_can_share_a_keyword(db_session):
    """Different unique-index buckets -- an ALL_MEDIA row and a SPECIFIC_MEDIA
    row on the same account may use the same keyword without conflict.
    """
    repo = AutomationRepository(db_session)
    user_id = uuid.uuid4()
    account_id = uuid.uuid4()

    await repo.create(
        user_id=user_id,
        instagram_account_id=account_id,
        keyword="guide",
        normalized_keyword=normalize_keyword("guide"),
        message_template="all media",
    )
    specific = await repo.create(
        user_id=user_id,
        instagram_account_id=account_id,
        keyword="guide",
        normalized_keyword=normalize_keyword("guide"),
        message_template="specific media",
        instagram_media_id="media-A",
        media_scope=MediaScope.SPECIFIC_MEDIA,
    )
    assert specific.instagram_media_id == "media-A"


async def test_list_for_user_filters_by_instagram_media_id(db_session):
    repo = AutomationRepository(db_session)
    user_id = uuid.uuid4()
    account_id = uuid.uuid4()

    await repo.create(
        user_id=user_id,
        instagram_account_id=account_id,
        keyword="all",
        normalized_keyword=normalize_keyword("all"),
        message_template="all media",
    )
    scoped = await repo.create(
        user_id=user_id,
        instagram_account_id=account_id,
        keyword="scoped",
        normalized_keyword=normalize_keyword("scoped"),
        message_template="scoped",
        instagram_media_id="media-A",
        media_scope=MediaScope.SPECIFIC_MEDIA,
    )

    results = await repo.list_for_user(user_id, instagram_media_id="media-A")
    assert [a.id for a in results] == [scoped.id]


async def test_list_for_user_by_media_ids_bulk_lookup(db_session):
    repo = AutomationRepository(db_session)
    user_id = uuid.uuid4()
    account_id = uuid.uuid4()

    media_a = await repo.create(
        user_id=user_id,
        instagram_account_id=account_id,
        keyword="a",
        normalized_keyword=normalize_keyword("a"),
        message_template="a",
        instagram_media_id="media-A",
        media_scope=MediaScope.SPECIFIC_MEDIA,
    )
    # media-B has no automation -- must be absent from the result, not null-padded.
    await repo.create(
        user_id=user_id,
        instagram_account_id=account_id,
        keyword="c",
        normalized_keyword=normalize_keyword("c"),
        message_template="c",
        instagram_media_id="media-C",
        media_scope=MediaScope.SPECIFIC_MEDIA,
    )

    results = await repo.list_for_user_by_media_ids(
        user_id, instagram_media_ids=["media-A", "media-B"]
    )
    assert [a.id for a in results] == [media_a.id]


async def test_list_for_user_by_media_ids_empty_list_returns_empty(db_session):
    repo = AutomationRepository(db_session)
    assert await repo.list_for_user_by_media_ids(uuid.uuid4(), instagram_media_ids=[]) == []

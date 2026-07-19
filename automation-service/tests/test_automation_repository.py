"""Integration tests for `AutomationRepository`, run against the real (migrated) `automation` schema."""

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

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

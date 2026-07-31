"""Integration tests for `MessageTemplateRepository`, against the real
(migrated) `automation` schema.
"""

import uuid

import pytest

from app.models.enums import MessageTemplateType
from app.repositories.message_template_repository import MessageTemplateRepository

pytestmark = pytest.mark.asyncio


async def test_create_defaults_to_generic_type(db_session):
    repo = MessageTemplateRepository(db_session)
    user_id = uuid.uuid4()

    template = await repo.create(
        user_id=user_id, name="Free PDF", content="Here: {{link}}", variables=["link"]
    )

    assert template.type == MessageTemplateType.GENERIC
    assert template.variables == ["link"]
    assert template.deleted_at is None


async def test_list_for_user_excludes_other_users_and_deleted(db_session):
    repo = MessageTemplateRepository(db_session)
    user_id = uuid.uuid4()
    other_user_id = uuid.uuid4()

    mine = await repo.create(user_id=user_id, name="Mine", content="hi", variables=[])
    await repo.create(user_id=other_user_id, name="Not mine", content="hi", variables=[])
    deleted = await repo.create(user_id=user_id, name="Deleted", content="hi", variables=[])
    await repo.soft_delete(deleted)

    results = await repo.list_for_user(user_id)

    assert [t.id for t in results] == [mine.id]


async def test_get_by_id_excludes_deleted_by_default(db_session):
    repo = MessageTemplateRepository(db_session)
    template = await repo.create(user_id=uuid.uuid4(), name="T", content="hi", variables=[])

    await repo.soft_delete(template)

    assert await repo.get_by_id(template.id) is None
    assert await repo.get_by_id(template.id, include_deleted=True) is not None


async def test_save_persists_in_place_mutation(db_session):
    repo = MessageTemplateRepository(db_session)
    template = await repo.create(user_id=uuid.uuid4(), name="Original", content="hi", variables=[])

    template.name = "Renamed"
    await repo.save(template)

    reloaded = await repo.get_by_id(template.id)
    assert reloaded.name == "Renamed"

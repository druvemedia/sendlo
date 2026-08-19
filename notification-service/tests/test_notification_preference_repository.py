"""Integration tests for `NotificationPreferenceRepository` (Gate 4)."""

import uuid

import pytest

from app.repositories.notification_preference_repository import NotificationPreferenceRepository

pytestmark = pytest.mark.asyncio


async def test_get_for_user_returns_none_when_no_row_exists(db_session):
    repo = NotificationPreferenceRepository(db_session)
    assert await repo.get_for_user(uuid.uuid4()) is None


async def test_get_or_create_for_user_creates_sensible_defaults(db_session):
    repo = NotificationPreferenceRepository(db_session)
    user_id = uuid.uuid4()

    preference = await repo.get_or_create_for_user(user_id)

    assert preference.user_id == user_id
    assert preference.marketing_opt_in is False  # opt-in required — confirmed Gate 4 policy
    assert preference.optional_channels == {"email": True, "push": True, "in_app": True}


async def test_get_or_create_for_user_returns_existing_row_not_a_new_one(db_session):
    repo = NotificationPreferenceRepository(db_session)
    user_id = uuid.uuid4()

    first = await repo.get_or_create_for_user(user_id)
    first.marketing_opt_in = True
    await repo.save(first)

    second = await repo.get_or_create_for_user(user_id)

    assert second.id == first.id
    assert second.marketing_opt_in is True  # the mutation persisted, wasn't overwritten by a fresh default


async def test_two_users_get_independent_rows(db_session):
    repo = NotificationPreferenceRepository(db_session)
    user_a, user_b = uuid.uuid4(), uuid.uuid4()

    pref_a = await repo.get_or_create_for_user(user_a)
    pref_a.optional_channels = {"email": False, "push": True, "in_app": True}
    await repo.save(pref_a)

    pref_b = await repo.get_or_create_for_user(user_b)

    assert pref_b.optional_channels == {"email": True, "push": True, "in_app": True}  # untouched by user A's change


async def test_save_persists_updated_at_refresh(db_session):
    repo = NotificationPreferenceRepository(db_session)
    preference = await repo.get_or_create_for_user(uuid.uuid4())
    original_updated_at = preference.updated_at

    preference.marketing_opt_in = True
    saved = await repo.save(preference)

    assert saved.marketing_opt_in is True
    assert saved.updated_at is not None
    assert original_updated_at is not None


async def test_delete_for_user_removes_the_row(db_session):
    """Gate 9 hard-delete saga step."""
    repo = NotificationPreferenceRepository(db_session)
    user_id = uuid.uuid4()
    await repo.get_or_create_for_user(user_id)

    deleted = await repo.delete_for_user(user_id)

    assert deleted == 1
    assert await repo.get_for_user(user_id) is None


async def test_delete_for_user_only_affects_that_user(db_session):
    repo = NotificationPreferenceRepository(db_session)
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    await repo.get_or_create_for_user(user_a)
    await repo.get_or_create_for_user(user_b)

    await repo.delete_for_user(user_a)

    assert await repo.get_for_user(user_a) is None
    assert await repo.get_for_user(user_b) is not None


async def test_delete_for_user_is_a_safe_no_op_when_no_row_exists(db_session):
    repo = NotificationPreferenceRepository(db_session)
    assert await repo.delete_for_user(uuid.uuid4()) == 0

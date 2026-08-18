"""`NotificationPreferenceService` — the creator-facing preference
read/update boundary (Gate 4). Cross-user isolation isn't a separate
code path to test here — every method takes `user_id` and threads it
straight to the repository's own `user_id`-scoped queries, so there is
no parameter through which one user's call could ever touch another
user's row (see `test_two_users_get_independent_rows` for the resulting
behavior)."""

import uuid

import pytest

from app.repositories.notification_preference_repository import NotificationPreferenceRepository
from app.services.notification_preference_service import NotificationPreferenceService
from sendlo_shared.exceptions import ValidationException

pytestmark = pytest.mark.asyncio


def _service(db_session) -> NotificationPreferenceService:
    return NotificationPreferenceService(preference_repo=NotificationPreferenceRepository(db_session))


async def test_get_preferences_returns_sensible_defaults_for_new_user(db_session):
    preference = await _service(db_session).get_preferences(uuid.uuid4())

    assert preference.marketing_opt_in is False
    assert preference.optional_channels == {"email": True, "push": True, "in_app": True}


async def test_update_preferences_sets_marketing_opt_in(db_session):
    service = _service(db_session)
    user_id = uuid.uuid4()

    updated = await service.update_preferences(user_id=user_id, marketing_opt_in=True, optional_channels=None)

    assert updated.marketing_opt_in is True
    refetched = await service.get_preferences(user_id)
    assert refetched.marketing_opt_in is True


async def test_update_preferences_merges_optional_channels_not_replaces(db_session):
    service = _service(db_session)
    user_id = uuid.uuid4()

    await service.update_preferences(user_id=user_id, marketing_opt_in=None, optional_channels={"email": False})
    updated = await service.update_preferences(
        user_id=user_id, marketing_opt_in=None, optional_channels={"in_app": False}
    )

    # Both toggles must be reflected — a PATCH for `in_app` must not have
    # reset `email` back to its default `True`.
    assert updated.optional_channels == {"email": False, "push": True, "in_app": False}


async def test_update_preferences_rejects_unknown_channel_key(db_session):
    service = _service(db_session)
    with pytest.raises(ValidationException):
        await service.update_preferences(
            user_id=uuid.uuid4(), marketing_opt_in=None, optional_channels={"carrier_pigeon": False}
        )


async def test_update_preferences_with_no_fields_is_a_safe_no_op(db_session):
    service = _service(db_session)
    user_id = uuid.uuid4()

    before = await service.get_preferences(user_id)
    after = await service.update_preferences(user_id=user_id, marketing_opt_in=None, optional_channels=None)

    assert after.marketing_opt_in == before.marketing_opt_in
    assert after.optional_channels == before.optional_channels


async def test_two_users_get_independent_rows(db_session):
    service = _service(db_session)
    user_a, user_b = uuid.uuid4(), uuid.uuid4()

    await service.update_preferences(user_id=user_a, marketing_opt_in=True, optional_channels=None)
    pref_b = await service.get_preferences(user_b)

    assert pref_b.marketing_opt_in is False  # user A's opt-in never touched user B's row

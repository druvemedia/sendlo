"""Integration tests for `UserRepository`, run against the real (migrated)
`auth` schema.
"""

import uuid

import pytest

from app.models.enums import AvatarSource
from app.repositories.user_repository import UserRepository
from sendlo_shared.exceptions import ConflictException

pytestmark = pytest.mark.asyncio


def _unique_email() -> str:
    return f"creator-{uuid.uuid4().hex[:10]}@example.com"


def _unique_phone() -> str:
    # 10^8-wide, disjoint from fixed +1415555xxxx numbers: API tests commit
    # their users, so a 10k-wide range collided across tests (~9% per run).
    return f"+9198{uuid.uuid4().int % 10**8:08d}"


async def test_create_verified_user_sets_email_verified_at(db_session):
    repo = UserRepository(db_session)
    email = _unique_email()

    user = await repo.create_verified_user(name="Ada", email=email, password_hash="hashed")

    assert user.email == email
    assert user.email_verified_at is not None
    assert user.phone is None
    assert user.phone_verified_at is None
    assert user.is_active is True
    assert user.deleted_at is None


async def test_create_verified_user_with_phone_sets_phone_verified_at(db_session):
    repo = UserRepository(db_session)
    email, phone = _unique_email(), _unique_phone()

    user = await repo.create_verified_user(name="Ada", email=email, phone=phone, password_hash="hashed")

    assert user.phone == phone
    assert user.phone_verified_at is not None


async def test_create_verified_user_respects_email_verified_false(db_session):
    """A Google sign-up where Google's own `email_verified` claim is false
    must not be treated as verified — see `AuthService.login_with_google`.
    """
    repo = UserRepository(db_session)
    email = _unique_email()

    user = await repo.create_verified_user(
        name="Ada", email=email, google_id="google-sub-1", email_verified=False
    )

    assert user.email_verified_at is None
    assert user.password_hash is None
    assert user.google_id == "google-sub-1"


async def test_get_by_email_is_case_insensitive(db_session):
    repo = UserRepository(db_session)
    email = _unique_email()
    await repo.create_verified_user(name="Ada", email=email.upper(), password_hash="hashed")

    fetched = await repo.get_by_email(email.lower())
    assert fetched is not None
    assert fetched.email == email.upper()


async def test_get_by_email_returns_none_for_unknown_email(db_session):
    repo = UserRepository(db_session)
    assert await repo.get_by_email("nobody@example.com") is None


async def test_get_by_phone_returns_matching_user(db_session):
    repo = UserRepository(db_session)
    email, phone = _unique_email(), _unique_phone()
    user = await repo.create_verified_user(name="Ada", email=email, phone=phone, password_hash="hashed")

    assert (await repo.get_by_phone(phone)).id == user.id
    assert await repo.get_by_phone(_unique_phone()) is None


async def test_get_by_google_id_returns_matching_user(db_session):
    repo = UserRepository(db_session)
    user = await repo.create_verified_user(
        name="Ada", email=_unique_email(), google_id="google-sub-2", email_verified=True
    )

    assert (await repo.get_by_google_id("google-sub-2")).id == user.id
    assert await repo.get_by_google_id("no-such-sub") is None


async def test_update_email_sets_new_verified_at(db_session):
    repo = UserRepository(db_session)
    user = await repo.create_verified_user(name="Ada", email=_unique_email(), password_hash="hashed")
    new_email = _unique_email()

    await repo.update_email(user, new_email=new_email)

    assert user.email == new_email
    assert user.email_verified_at is not None


async def test_update_phone_sets_new_verified_at(db_session):
    repo = UserRepository(db_session)
    user = await repo.create_verified_user(name="Ada", email=_unique_email(), password_hash="hashed")
    new_phone = _unique_phone()

    await repo.update_phone(user, new_phone=new_phone)

    assert user.phone == new_phone
    assert user.phone_verified_at is not None


async def test_set_password_updates_hash(db_session):
    repo = UserRepository(db_session)
    user = await repo.create_verified_user(name="Ada", email=_unique_email(), password_hash="old-hash")

    await repo.set_password(user, password_hash="new-hash")

    assert user.password_hash == "new-hash"


async def test_link_google_account_sets_google_id(db_session):
    repo = UserRepository(db_session)
    user = await repo.create_verified_user(name="Ada", email=_unique_email(), password_hash="hashed")

    await repo.link_google_account(user, google_id="google-sub-3")

    assert user.google_id == "google-sub-3"


async def test_link_google_account_rejects_relink_to_different_account(db_session):
    repo = UserRepository(db_session)
    user = await repo.create_verified_user(name="Ada", email=_unique_email(), password_hash="hashed")
    await repo.link_google_account(user, google_id="google-sub-4")

    with pytest.raises(ConflictException):
        await repo.link_google_account(user, google_id="google-sub-5")


async def test_link_google_account_is_idempotent_for_same_id(db_session):
    repo = UserRepository(db_session)
    user = await repo.create_verified_user(name="Ada", email=_unique_email(), password_hash="hashed")

    await repo.link_google_account(user, google_id="google-sub-6")
    await repo.link_google_account(user, google_id="google-sub-6")  # must not raise

    assert user.google_id == "google-sub-6"


async def test_unlink_google_account_clears_google_id(db_session):
    repo = UserRepository(db_session)
    user = await repo.create_verified_user(
        name="Ada", email=_unique_email(), google_id="google-sub-7", email_verified=True
    )

    await repo.unlink_google_account(user)

    assert user.google_id is None


async def test_update_name_sets_new_name(db_session):
    repo = UserRepository(db_session)
    user = await repo.create_verified_user(name="Ada", email=_unique_email(), password_hash="hashed")

    await repo.update_name(user, new_name="Ada Lovelace")

    assert user.name == "Ada Lovelace"


async def test_update_avatar_sets_url_and_source(db_session):
    repo = UserRepository(db_session)
    user = await repo.create_verified_user(name="Ada", email=_unique_email(), password_hash="hashed")

    await repo.update_avatar(user, url="http://localhost/avatars/x/y.webp", source=AvatarSource.UPLOADED)

    assert user.avatar_url == "http://localhost/avatars/x/y.webp"
    assert user.avatar_source == AvatarSource.UPLOADED


async def test_update_avatar_can_switch_source(db_session):
    repo = UserRepository(db_session)
    user = await repo.create_verified_user(name="Ada", email=_unique_email(), password_hash="hashed")
    await repo.update_avatar(user, url="http://localhost/avatars/x/google.webp", source=AvatarSource.GOOGLE)

    await repo.update_avatar(user, url="http://localhost/avatars/x/uploaded.webp", source=AvatarSource.UPLOADED)

    assert user.avatar_url == "http://localhost/avatars/x/uploaded.webp"
    assert user.avatar_source == AvatarSource.UPLOADED


async def test_clear_avatar_resets_both_fields(db_session):
    repo = UserRepository(db_session)
    user = await repo.create_verified_user(name="Ada", email=_unique_email(), password_hash="hashed")
    await repo.update_avatar(user, url="http://localhost/avatars/x/y.webp", source=AvatarSource.UPLOADED)

    await repo.clear_avatar(user)

    assert user.avatar_url is None
    assert user.avatar_source is None


async def test_new_user_has_no_avatar_by_default(db_session):
    repo = UserRepository(db_session)
    user = await repo.create_verified_user(name="Ada", email=_unique_email(), password_hash="hashed")

    assert user.avatar_url is None
    assert user.avatar_source is None


async def test_soft_delete_hides_user_from_default_queries(db_session):
    repo = UserRepository(db_session)
    email = _unique_email()
    user = await repo.create_verified_user(name="Ada", email=email, password_hash="hashed")

    await repo.soft_delete(user)

    assert await repo.get_by_id(user.id) is None
    assert await repo.get_by_id(user.id, include_deleted=True) is not None
    assert await repo.get_by_email(email) is None

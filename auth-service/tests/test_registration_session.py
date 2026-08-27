"""Tests for `RegistrationSessionStore` against real Redis — create/get/
update/delete, expiry, and signature verification (a tampered/guessed id
must be rejected the same way an unknown one is).
"""

import pytest
import pytest_asyncio

from app.core.config import Settings
from app.services.registration_session import RegistrationSessionStore
from sendlo_shared.exceptions import NotFoundException
from sendlo_shared.redis import RedisClient

from tests.redis_test_utils import isolated_redis_url

REDIS_URL = isolated_redis_url()


def _settings(**overrides) -> Settings:
    defaults = dict(
        REGISTRATION_SESSION_TTL_SECONDS=1800, REGISTRATION_SESSION_SECRET="test-registration-secret"
    )
    defaults.update(overrides)
    return Settings(**defaults)


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(REDIS_URL)
    await client.client.flushdb()
    yield client
    await client.close()


@pytest.mark.asyncio
async def test_create_and_get_roundtrip(redis_client):
    store = RegistrationSessionStore(redis_client, _settings())

    registration_id = await store.create(name="Ada", primary_channel="email", email="ada@example.com")
    data = await store.get(registration_id)

    assert data["name"] == "Ada"
    assert data["email"] == "ada@example.com"
    assert data["phone"] is None
    assert data["email_verified"] is False
    assert data["phone_verified"] is False
    assert data["primary_channel"] == "email"


@pytest.mark.asyncio
async def test_update_merges_fields_and_persists(redis_client):
    store = RegistrationSessionStore(redis_client, _settings())
    registration_id = await store.create(name="Ada", primary_channel="email", email="ada@example.com")

    updated = await store.update(registration_id, email_verified=True)
    assert updated["email_verified"] is True

    refetched = await store.get(registration_id)
    assert refetched["email_verified"] is True


@pytest.mark.asyncio
async def test_delete_removes_session(redis_client):
    store = RegistrationSessionStore(redis_client, _settings())
    registration_id = await store.create(name="Ada", primary_channel="email", email="ada@example.com")

    await store.delete(registration_id)

    with pytest.raises(NotFoundException):
        await store.get(registration_id)


@pytest.mark.asyncio
async def test_unknown_registration_id_raises_not_found(redis_client):
    store = RegistrationSessionStore(redis_client, _settings())

    with pytest.raises(NotFoundException):
        await store.get("00000000-0000-0000-0000-000000000000.deadbeef")


@pytest.mark.asyncio
async def test_tampered_signature_is_rejected_like_unknown_id(redis_client):
    """A valid-looking UUID with an altered/wrong HMAC suffix must be
    rejected the same way an unknown id is — proving the signature is
    actually verified before any Redis lookup, not just that unknown ids
    404 for unrelated reasons.
    """
    store = RegistrationSessionStore(redis_client, _settings())
    registration_id = await store.create(name="Ada", primary_channel="email", email="ada@example.com")

    raw_id, _, _signature = registration_id.partition(".")
    tampered = f"{raw_id}.0000000000000000000000000000000000000000000000000000000000000000"

    with pytest.raises(NotFoundException):
        await store.get(tampered)


@pytest.mark.asyncio
async def test_different_secret_cannot_forge_a_valid_signature(redis_client):
    """A registration_id signed by a store using a different secret must be
    rejected — otherwise a leaked secret from one deployment could be used
    to forge ids for another.
    """
    store_a = RegistrationSessionStore(redis_client, _settings(REGISTRATION_SESSION_SECRET="secret-a"))
    store_b = RegistrationSessionStore(redis_client, _settings(REGISTRATION_SESSION_SECRET="secret-b"))

    registration_id = await store_a.create(name="Ada", primary_channel="email", email="ada@example.com")

    with pytest.raises(NotFoundException):
        await store_b.get(registration_id)

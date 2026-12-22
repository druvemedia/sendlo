"""Unified Notifications Phase 0 — API: `GET /notifications/device-tokens`,
strict registration validation, the per-user registration rate limit, and
cross-user token takeover through the public endpoint. Commits through the
app's own session machinery, so every test removes its rows.

Redis is replaced by an in-process counter (`_FakeRedis`); no network.
"""

import uuid

import pytest
from fastapi.testclient import TestClient

import app.api.deps as deps
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.device_token import DeviceToken
from sendlo_shared.security import create_access_token

settings = get_settings()
URL = "/api/v1/notifications/device-tokens"


def _auth(user_id: uuid.UUID) -> dict[str, str]:
    token = create_access_token(
        subject=str(user_id), secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        session_id=str(uuid.uuid4()), issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


def _ios(device_id: str = "4f0c8e3a-1b2c-4d5e-8f90-1234567890ab", token: str | None = None) -> dict:
    return {"platform": "IOS", "device_id": device_id, "credential": {"device_token": token or uuid.uuid4().hex * 2}}


class _FakeRedis:
    def __init__(self, *, fail: bool = False) -> None:
        self.counts: dict[str, int] = {}
        self.fail = fail

    async def is_rate_limited(self, identifier, *, limit, window_seconds):
        if self.fail:
            raise ConnectionError("redis down")
        self.counts[identifier] = self.counts.get(identifier, 0) + 1
        return self.counts[identifier] > limit


@pytest.fixture
def fake_redis(monkeypatch):
    redis = _FakeRedis()
    monkeypatch.setattr(deps, "get_redis_client", lambda: redis)
    monkeypatch.setattr(deps.settings, "enable_rate_limit", True)
    return redis


@pytest.fixture
def users():
    created: list[uuid.UUID] = []

    def make() -> uuid.UUID:
        created.append(uuid.uuid4())
        return created[-1]

    yield make

    async def cleanup():
        async with database.session_scope() as session:
            await session.execute(DeviceToken.__table__.delete().where(DeviceToken.user_id.in_(created)))
        await database.dispose()

    import asyncio
    asyncio.run(cleanup())


def test_list_requires_authentication():
    with TestClient(app) as c:
        assert c.get(URL).status_code == 401


def test_list_returns_only_my_devices_and_never_credentials(users, fake_redis):
    me, other = users(), users()
    with TestClient(app) as c:
        mine = c.post(URL, headers=_auth(me), json={**_ios("mine"), "apns_environment": "sandbox", "app_version": "1.0.1"})
        c.post(URL, headers=_auth(other), json=_ios("theirs"))
        listed = c.get(URL, headers=_auth(me))
    assert mine.status_code == 200
    data = listed.json()["data"]
    assert [d["device_id"] for d in data] == ["mine"]
    assert data[0]["apns_environment"] == "sandbox" and data[0]["app_version"] == "1.0.1"
    assert data[0]["last_seen_at"] is not None
    assert "credential" not in data[0] and "token_hash" not in data[0]


@pytest.mark.parametrize("body", [
    {"platform": "IOS", "device_id": "x" * 256, "credential": {"device_token": "ab" * 32}},
    {"platform": "IOS", "device_id": "d", "credential": {"device_token": "ExponentPushToken[abc]"}},
    {"platform": "ANDROID", "device_id": "d", "credential": {"device_token": "ab" * 32}},
    {"platform": "WEB", "device_id": "d", "credential": {"endpoint": "https://10.0.0.5/x", "keys": {"p256dh": "a", "auth": "b"}}},
])
def test_invalid_registration_is_a_422_that_does_not_echo_the_token(users, fake_redis, body):
    with TestClient(app) as c:
        response = c.post(URL, headers=_auth(users()), json=body)
    assert response.status_code == 422
    assert "ExponentPushToken[abc]" not in response.text
    assert "10.0.0.5" not in response.text


def test_registration_is_rate_limited_per_user(users, fake_redis, monkeypatch):
    monkeypatch.setattr(deps.settings, "notification_device_register_rate_limit_per_minute", 2)
    me, other = users(), users()
    with TestClient(app) as c:
        codes = [c.post(URL, headers=_auth(me), json=_ios("same")).status_code for _ in range(3)]
        other_code = c.post(URL, headers=_auth(other), json=_ios("same")).status_code
    assert codes == [200, 200, 429]
    assert other_code == 200, "the limit is per user"


def test_registration_still_works_when_redis_is_unreachable(users, monkeypatch):
    monkeypatch.setattr(deps, "get_redis_client", lambda: _FakeRedis(fail=True))
    monkeypatch.setattr(deps.settings, "enable_rate_limit", True)
    with TestClient(app) as c:
        assert c.post(URL, headers=_auth(users()), json=_ios()).status_code == 200


def test_another_account_registering_my_phones_token_takes_it_over(users, fake_redis):
    first, second = users(), users()
    token = uuid.uuid4().hex * 2
    with TestClient(app) as c:
        c.post(URL, headers=_auth(first), json=_ios("phone", token))
        c.post(URL, headers=_auth(second), json=_ios("phone", token))
        first_list = c.get(URL, headers=_auth(first)).json()["data"]
        second_list = c.get(URL, headers=_auth(second)).json()["data"]
    assert [d["is_valid"] for d in first_list] == [False]
    assert [d["is_valid"] for d in second_list] == [True]

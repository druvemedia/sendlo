"""WA-3: a ticket is redeemed once even under concurrency, and an open socket ends when the right to it does."""

import asyncio
import time
import uuid

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import app.core.account_restriction as account_restriction
from app.api.deps import get_redis_client
from app.api.v1 import realtime
from app.core.config import get_settings
from app.main import app
from sendlo_shared.account_restrictions import AccountRestricted, RestrictionState, RestrictionUnknown
from sendlo_shared.redis import RedisClient
from sendlo_shared.security import create_access_token
from tests.redis_test_utils import isolated_redis_url

TICKET_URL = "/api/v1/whatsapp/realtime/ticket"


class Gate:
    value = RestrictionState.ALLOW

    async def state(self, user_id):
        return self.value

    async def require_allowed(self, user_id):
        if self.value is RestrictionState.RESTRICTED:
            raise AccountRestricted()
        if self.value is RestrictionState.UNKNOWN:
            raise RestrictionUnknown()


@pytest.fixture
def gate(monkeypatch):
    gate = Gate()
    monkeypatch.setattr(account_restriction, "restriction_gate", gate)
    monkeypatch.setattr(realtime, "_AUTHORIZATION_CHECK_INTERVAL_SECONDS", 0.05)
    return gate


@pytest.fixture
def client(gate):
    redis = RedisClient(isolated_redis_url())
    app.dependency_overrides[get_redis_client] = lambda: redis
    with TestClient(app) as test_client:
        test_client.app_redis = redis
        yield test_client
    app.dependency_overrides.pop(get_redis_client, None)


def _auth() -> dict[str, str]:
    s = get_settings()
    token = create_access_token(
        subject=str(uuid.uuid4()), secret_key=s.jwt_secret_key, algorithm=s.jwt_algorithm, issuer=s.jwt_issuer,
        audience=s.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


def _ticket(client) -> str:
    return client.post(TICKET_URL, headers=_auth()).json()["data"]["ticket"]


def _stream(client, ticket):
    return client.websocket_connect(f"/api/v1/whatsapp/realtime/stream?ticket={ticket}")


def _close_code(client, ticket) -> int:
    with pytest.raises(WebSocketDisconnect) as caught:
        with _stream(client, ticket) as ws:
            while True:
                ws.receive_text()
    return caught.value.code


def test_of_many_simultaneous_uses_of_a_ticket_exactly_one_succeeds(client, monkeypatch):
    ticket = _ticket(client)
    execute = client.app_redis.client.execute_command

    async def over_a_network(*args, **kwargs):
        """Other connections' commands run between any two of ours, as with a Redis on another host."""
        await asyncio.sleep(0.01)
        result = await execute(*args, **kwargs)
        await asyncio.sleep(0.01)
        return result

    monkeypatch.setattr(client.app_redis.client, "execute_command", over_a_network)

    async def redeem_together():
        return await asyncio.gather(*(realtime._redeem_ticket(client.app_redis, ticket) for _ in range(25)))

    results = client.portal.call(redeem_together)
    assert sum(result is not None for result in results) == 1


def test_an_open_socket_closes_when_the_access_token_expires(client):
    ticket, key = _ticket(client), "whatsapp:realtime:ticket:"

    async def shorten(seconds: float) -> None:
        stored = await client.app_redis.get_json(key + ticket)
        assert 890 < stored["expires_at"] - time.time() <= 900  # the access token's own expiry
        await client.app_redis.set_json(key + ticket, {**stored, "expires_at": time.time() + seconds}, ttl_seconds=30)

    client.portal.call(shorten, 0.5)
    started = time.time()
    with pytest.raises(WebSocketDisconnect) as caught:
        with _stream(client, ticket) as ws:  # accepted: the token is still valid
            ws.receive_text()
    assert caught.value.code == 4401
    assert 0.2 < time.time() - started < 5


@pytest.mark.parametrize(("state", "code"), [(RestrictionState.RESTRICTED, 4403), (RestrictionState.UNKNOWN, 1013)])
def test_restriction_closes_an_open_socket_and_refuses_a_new_one(client, gate, state, code):
    open_ticket, later_ticket = _ticket(client), _ticket(client)
    with pytest.raises(WebSocketDisconnect) as caught:
        with _stream(client, open_ticket) as ws:
            gate.value = state
            ws.receive_text()
    assert caught.value.code == code
    assert _close_code(client, later_ticket) == code


@pytest.mark.parametrize(("state", "status"), [(RestrictionState.RESTRICTED, 403), (RestrictionState.UNKNOWN, 503)])
def test_a_ticket_needs_an_unrestricted_account(client, gate, state, status):
    gate.value = state
    assert client.post(TICKET_URL, headers=_auth()).status_code == status


@pytest.mark.parametrize("stored", ['{"user_id": "%s"}' % uuid.uuid4(), "null", "[]", "nonsense", '{"user_id": "x"}'])
def test_an_unusable_stored_ticket_is_refused_and_removed(client, stored):
    async def store():
        await client.app_redis.client.set("whatsapp:realtime:ticket:old", stored, ex=30)

    async def left():
        return await client.app_redis.client.get("whatsapp:realtime:ticket:old")

    client.portal.call(store)
    assert _close_code(client, "old") == 4401
    assert client.portal.call(left) is None

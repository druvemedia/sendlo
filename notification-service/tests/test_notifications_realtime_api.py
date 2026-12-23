"""R2: `POST /api/v1/notifications/realtime/ticket` and the `/api/v1/notifications/realtime/stream` WebSocket, end
to end through the real app and a real Redis (an isolated DB index; channels are per random user id).

Security: ticket creation needs a valid JWT; tickets are single-use (also under a race), short-lived and stored
hashed; a socket only ever receives its own user's events; only allowlisted events with ids/counts are relayed;
the feature switch closes everything; Redis failures refuse cleanly; per-user connection cap; oversized client
frames; connection lifetime.

Same discipline as whatsapp-service's `test_realtime_api.py`: the app runs on TestClient's own event loop, so every
test-side Redis touch builds and closes its own `RedisClient` inside one `asyncio.run(...)`. Each WebSocket test sets
a short connection lifetime, so a regression ends the socket (code 4408) instead of hanging the suite.
"""

import asyncio
import hashlib
import json
import re
import time
import uuid

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.api.v1 import notifications_realtime as api
from app.core.config import get_settings
from app.main import app
from app.services import notification_realtime as rt
from sendlo_shared.redis import RedisClient
from sendlo_shared.security import create_access_token

TICKET_URL = "/api/v1/notifications/realtime/ticket"
STREAM_URL = "/api/v1/notifications/realtime/stream"
_DB_INDEX = re.compile(r"(/)(\d+)$")


def _redis_url() -> str:
    url = get_settings().redis_url
    return _DB_INDEX.sub(r"\g<1>15", url) if _DB_INDEX.search(url) else f"{url.rstrip('/')}/15"


def _auth(user_id: uuid.UUID) -> dict[str, str]:
    settings = get_settings()
    token = create_access_token(
        subject=str(user_id), secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        session_id=str(uuid.uuid4()), issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def enabled(monkeypatch):
    """The switch on, with test-sized timings."""
    settings = get_settings()
    monkeypatch.setattr(settings, "notifications_realtime_enabled", True)
    monkeypatch.setattr(settings, "notifications_realtime_heartbeat_seconds", 5)
    monkeypatch.setattr(settings, "notifications_realtime_max_connection_seconds", 8)
    monkeypatch.setattr(settings, "notifications_realtime_max_connections_per_user", 5)
    monkeypatch.setattr(settings, "enable_rate_limit", True)
    return settings


@pytest.fixture(autouse=True)
def _isolated_redis():
    app_redis = RedisClient(_redis_url())
    app.dependency_overrides[api.get_realtime_redis] = lambda: app_redis
    yield
    app.dependency_overrides.pop(api.get_realtime_redis, None)


def _run(coro_fn, *args, **kwargs):
    async def main():
        client = RedisClient(_redis_url())
        try:
            return await coro_fn(client, *args, **kwargs)
        finally:
            await client.close()

    return asyncio.run(main())


async def _wait_subscribed(redis: RedisClient, user_id: uuid.UUID, count: int = 1) -> None:
    channel = rt.user_channel(user_id)
    deadline = time.monotonic() + 3
    while (await redis.client.pubsub_numsub(channel))[0][1] < count:
        assert time.monotonic() < deadline, f"no subscriber on {channel}"
        await asyncio.sleep(0.02)


async def _publish(redis: RedisClient, user_id: uuid.UUID, *raw: str) -> None:
    await _wait_subscribed(redis, user_id)
    for payload in raw:
        await redis.client.publish(rt.user_channel(user_id), payload)


async def _numsub(redis: RedisClient, user_id: uuid.UUID) -> int:
    return (await redis.client.pubsub_numsub(rt.user_channel(user_id)))[0][1]


def _ticket(client: TestClient, user_id: uuid.UUID) -> str:
    response = client.post(TICKET_URL, headers=_auth(user_id))
    assert response.status_code == 200, response.text
    return response.json()["data"]["ticket"]


def _refused(client: TestClient, url: str) -> int:
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(url):
            pass
    return exc.value.code


def _next_non_heartbeat(ws) -> dict:
    while True:
        frame = ws.receive_json()
        if frame["event"] != "heartbeat":
            return frame


# --- the switch --------------------------------------------------------------------------------------------------


def test_switched_off_there_is_no_ticket_and_no_stream(monkeypatch):
    monkeypatch.setattr(get_settings(), "notifications_realtime_enabled", False)
    user_id = uuid.uuid4()
    ticket = _run(rt.mint_ticket, user_id=user_id, ttl_seconds=30)  # a valid ticket made directly
    with TestClient(app) as client:
        response = client.post(TICKET_URL, headers=_auth(user_id))
        assert response.status_code == 404
        assert _refused(client, f"{STREAM_URL}?ticket={ticket}") == api.CLOSE_DISABLED


# --- ticket creation ---------------------------------------------------------------------------------------------


def test_ticket_creation_requires_a_valid_jwt(enabled):
    with TestClient(app) as client:
        assert client.post(TICKET_URL).status_code == 401
        assert client.post(TICKET_URL, headers={"Authorization": "Bearer not-a-jwt"}).status_code == 401


def test_a_ticket_is_short_lived_opaque_and_stored_hashed(enabled):
    user_id = uuid.uuid4()
    with TestClient(app) as client:
        response = client.post(TICKET_URL, headers=_auth(user_id))
    data = response.json()["data"]
    assert response.status_code == 200
    assert data["expires_in"] == 30 and data["stream_path"] == STREAM_URL and data["heartbeat_seconds"] == 5
    ticket = data["ticket"]
    assert str(user_id) not in ticket

    async def inspect(redis):
        key = "notification:realtime:ticket:" + hashlib.sha256(ticket.encode()).hexdigest()
        raw_key_hit = await redis.client.exists("notification:realtime:ticket:" + ticket)
        return await redis.client.get(key), await redis.client.ttl(key), raw_key_hit

    stored, ttl, raw_key_hit = _run(inspect)
    assert json.loads(stored) == {"user_id": str(user_id)}
    assert 0 < ttl <= 30
    assert raw_key_hit == 0


def test_ticket_creation_is_rate_limited_per_user(enabled, monkeypatch):
    monkeypatch.setattr(enabled, "notifications_realtime_ticket_rate_limit_per_minute", 2)
    user_id, other = uuid.uuid4(), uuid.uuid4()
    with TestClient(app) as client:
        assert [client.post(TICKET_URL, headers=_auth(user_id)).status_code for _ in range(3)] == [200, 200, 429]
        assert client.post(TICKET_URL, headers=_auth(other)).status_code == 200


def test_without_redis_ticket_creation_answers_503(enabled):
    app.dependency_overrides[api.get_realtime_redis] = lambda: RedisClient("redis://127.0.0.1:1/0")
    with TestClient(app) as client:
        response = client.post(TICKET_URL, headers=_auth(uuid.uuid4()))
    assert response.status_code == 503
    assert response.json()["success"] is False
    assert "ticket" not in json.dumps(response.json()["data"] or {})


# --- the handshake -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("query", ["", "?ticket=", "?ticket=not-a-real-ticket", "?ticket=" + "x" * 500])
def test_the_stream_refuses_a_missing_or_unknown_ticket(enabled, query):
    with TestClient(app) as client:
        assert _refused(client, STREAM_URL + query) == api.CLOSE_UNAUTHORIZED


def test_a_ticket_opens_one_socket_only(enabled):
    user_id = uuid.uuid4()
    with TestClient(app) as client:
        ticket = _ticket(client, user_id)
        with client.websocket_connect(f"{STREAM_URL}?ticket={ticket}") as ws:
            ready = ws.receive_json()
            assert ready == {"event": "ready", "data": {"heartbeat_seconds": 5, "max_connection_seconds": 8}}
            # The same ticket again, while the first socket is open and after it.
            assert _refused(client, f"{STREAM_URL}?ticket={ticket}") == api.CLOSE_UNAUTHORIZED
        assert _refused(client, f"{STREAM_URL}?ticket={ticket}") == api.CLOSE_UNAUTHORIZED


def test_concurrent_use_of_one_ticket_lets_exactly_one_through():
    user_id = uuid.uuid4()

    async def race(redis):
        ticket = await rt.mint_ticket(redis, user_id=user_id, ttl_seconds=30)
        others = [RedisClient(_redis_url()) for _ in range(9)]
        try:
            return await asyncio.gather(*(rt.consume_ticket(r, ticket) for r in [redis, *others]))
        finally:
            for r in others:
                await r.close()

    results = _run(race)
    assert results.count(user_id) == 1
    assert results.count(None) == 9


def test_an_expired_ticket_is_refused(enabled):
    user_id = uuid.uuid4()
    ticket = _run(rt.mint_ticket, user_id=user_id, ttl_seconds=1)
    time.sleep(1.6)
    with TestClient(app) as client:
        assert _refused(client, f"{STREAM_URL}?ticket={ticket}") == api.CLOSE_UNAUTHORIZED


def test_without_redis_the_stream_refuses(enabled):
    app.dependency_overrides[api.get_realtime_redis] = lambda: RedisClient("redis://127.0.0.1:1/0")
    with TestClient(app) as client:
        assert _refused(client, f"{STREAM_URL}?ticket={'t' * 43}") == api.CLOSE_SERVER_ERROR


# --- relaying ----------------------------------------------------------------------------------------------------


def test_a_user_receives_only_their_own_events(enabled):
    alice, bob = uuid.uuid4(), uuid.uuid4()
    nid_a, nid_b = uuid.uuid4(), uuid.uuid4()
    with TestClient(app) as client:
        ta, tb = _ticket(client, alice), _ticket(client, bob)
        with client.websocket_connect(f"{STREAM_URL}?ticket={ta}") as ws_a, client.websocket_connect(
            f"{STREAM_URL}?ticket={tb}"
        ) as ws_b:
            ws_a.receive_json(), ws_b.receive_json()  # ready

            async def publish(redis):
                await _wait_subscribed(redis, alice)
                await _wait_subscribed(redis, bob)
                pub = rt.NotificationRealtimePublisher(
                    enabled=True, redis_provider=lambda: redis, timeout_seconds=2, cooldown_seconds=0
                )
                # Bob's event first: an isolation failure would deliver it to Alice before her own.
                await pub.notification_created(user_id=bob, notification_id=nid_b)
                await pub.notification_created(user_id=alice, notification_id=nid_a)

            _run(publish)
            assert _next_non_heartbeat(ws_a) == {"event": "notification.created", "data": {"id": str(nid_a)}}
            assert _next_non_heartbeat(ws_b) == {"event": "notification.created", "data": {"id": str(nid_b)}}


def test_all_three_events_are_relayed_with_ids_and_counts_only(enabled):
    user_id, nid = uuid.uuid4(), uuid.uuid4()
    with TestClient(app) as client:
        with client.websocket_connect(f"{STREAM_URL}?ticket={_ticket(client, user_id)}") as ws:
            ws.receive_json()

            async def publish(redis):
                await _wait_subscribed(redis, user_id)
                pub = rt.NotificationRealtimePublisher(
                    enabled=True, redis_provider=lambda: redis, timeout_seconds=2, cooldown_seconds=0
                )
                await pub.notification_created(user_id=user_id, notification_id=nid)
                await pub.notifications_read(user_id=user_id, notification_ids=[nid])
                await pub.all_read(user_id=user_id, marked_read=7)

            _run(publish)
            frames = [_next_non_heartbeat(ws) for _ in range(3)]
    assert frames == [
        {"event": "notification.created", "data": {"id": str(nid)}},
        {"event": "notification.read", "data": {"ids": [str(nid)]}},
        {"event": "notification.read_all", "data": {"marked_read": 7}},
    ]


def test_anything_else_on_the_channel_is_dropped(enabled):
    user_id, nid = uuid.uuid4(), uuid.uuid4()
    leaked = json.dumps({"event": "notification.created", "data": {"id": "x", "title": "Payment failed", "body": "B"}})
    foreign = json.dumps({"event": "message.created", "data": {"wa_message_id": "wamid.1"}})
    good = rt.build_event(rt.EVENT_CREATED, {"id": str(nid)})
    with TestClient(app) as client:
        with client.websocket_connect(f"{STREAM_URL}?ticket={_ticket(client, user_id)}") as ws:
            ws.receive_json()
            _run(_publish, user_id, "not json", leaked, foreign, good)
            assert _next_non_heartbeat(ws) == {"event": "notification.created", "data": {"id": str(nid)}}


def test_a_quiet_socket_gets_heartbeats(enabled, monkeypatch):
    monkeypatch.setattr(enabled, "notifications_realtime_heartbeat_seconds", 1)
    with TestClient(app) as client:
        with client.websocket_connect(f"{STREAM_URL}?ticket={_ticket(client, uuid.uuid4())}") as ws:
            assert ws.receive_json()["event"] == "ready"
            started = time.monotonic()
            assert ws.receive_json() == {"event": "heartbeat", "data": {}}
            assert ws.receive_json() == {"event": "heartbeat", "data": {}}
            assert time.monotonic() - started < 5


# --- limits and timeouts -----------------------------------------------------------------------------------------


def test_a_connection_ends_at_its_lifetime(enabled, monkeypatch):
    monkeypatch.setattr(enabled, "notifications_realtime_max_connection_seconds", 1)
    with TestClient(app) as client:
        with client.websocket_connect(f"{STREAM_URL}?ticket={_ticket(client, uuid.uuid4())}") as ws:
            ws.receive_json()
            with pytest.raises(WebSocketDisconnect) as exc:
                while True:
                    ws.receive_json()
    assert exc.value.code == api.CLOSE_LIFETIME


def test_connections_per_user_are_capped_and_released(enabled, monkeypatch):
    monkeypatch.setattr(enabled, "notifications_realtime_max_connections_per_user", 1)
    user_id = uuid.uuid4()
    with TestClient(app) as client:
        with client.websocket_connect(f"{STREAM_URL}?ticket={_ticket(client, user_id)}") as ws:
            ws.receive_json()
            assert _refused(client, f"{STREAM_URL}?ticket={_ticket(client, user_id)}") == api.CLOSE_TOO_MANY
            # Another user is not affected.
            with client.websocket_connect(f"{STREAM_URL}?ticket={_ticket(client, uuid.uuid4())}") as other:
                assert other.receive_json()["event"] == "ready"
        deadline = time.monotonic() + 3
        while api.connection_limiter.open_count(user_id):
            assert time.monotonic() < deadline
            time.sleep(0.02)
        with client.websocket_connect(f"{STREAM_URL}?ticket={_ticket(client, user_id)}") as ws:
            assert ws.receive_json()["event"] == "ready"


def test_an_oversized_client_frame_closes_the_socket(enabled):
    with TestClient(app) as client:
        with client.websocket_connect(f"{STREAM_URL}?ticket={_ticket(client, uuid.uuid4())}") as ws:
            ws.receive_json()
            ws.send_text("ping")  # small frames are ignored
            ws.send_text("x" * 1000)
            with pytest.raises(WebSocketDisconnect) as exc:
                while True:
                    ws.receive_json()
    assert exc.value.code == api.CLOSE_TOO_BIG


def test_the_subscription_ends_with_the_socket(enabled):
    user_id = uuid.uuid4()
    with TestClient(app) as client:
        with client.websocket_connect(f"{STREAM_URL}?ticket={_ticket(client, user_id)}") as ws:
            ws.receive_json()
            assert _run(_numsub, user_id) == 1
        deadline = time.monotonic() + 3
        while _run(_numsub, user_id) or api.connection_limiter.open_count(user_id):
            assert time.monotonic() < deadline, "subscription or connection slot outlived the socket"
            time.sleep(0.05)

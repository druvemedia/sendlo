"""Tests for the WhatsApp realtime WebSocket channel (Phase 1D):
`POST /api/v1/whatsapp/realtime/ticket` and
`GET /api/v1/whatsapp/realtime/stream` — ticket security, WebSocket
authentication/rejection, per-user channel isolation, disconnect cleanup,
and delivery of a published Redis event to the correct connection.

Run against a real, isolated Redis DB index (never the live keyspace —
see `tests/redis_test_utils.py`), swapped into the app via
`app.dependency_overrides` on `get_redis_client`, the same override
pattern `test_conversations_api.py` uses for `get_conversation_service`.

Redis-side probing/publishing from the test body itself is deliberately
NEVER done through the same `RedisClient` object the app uses: Starlette's
`TestClient.websocket_connect`/`.post` run the ASGI app on its own
background-thread event loop, distinct from the test function's own
thread. A `redis.asyncio` connection pool is bound to whichever loop first
uses it (the same class of bug this codebase has already hit with
asyncpg — see `test_conversations_api.py`'s module docstring), so every
test-side touch point below builds and closes its own throwaway
`RedisClient` inside one `asyncio.run(...)` call rather than reusing one
across calls or sharing the app's instance.
"""

import asyncio
import json
import uuid

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.api.deps import get_redis_client
from app.core.config import get_settings
from app.main import app
from app.services.realtime_publisher import publish_event, user_channel
from sendlo_shared.redis import RedisClient
from sendlo_shared.security import create_access_token
from tests.redis_test_utils import isolated_redis_url


def _auth_header(user_id: uuid.UUID | None = None) -> dict[str, str]:
    settings = get_settings()
    token = create_access_token(
        subject=str(user_id or uuid.uuid4()),
        secret_key=settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
        session_id=str(uuid.uuid4()),
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)
def _override_redis():
    """The instance the *app* uses, for the whole test — only ever touched
    from TestClient's own background loop, never directly from test code."""
    app_redis = RedisClient(isolated_redis_url())
    app.dependency_overrides[get_redis_client] = lambda: app_redis
    yield
    app.dependency_overrides.pop(get_redis_client, None)


async def _wait_until_subscribed_and_publish(channel: str, *, event_type: str, data: dict) -> None:
    """One throwaway `RedisClient`, one event loop (this call's own, via
    `asyncio.run`): polls until a subscriber is registered on `channel`
    (avoids racing the server's own `pubsub.subscribe()` inside
    `_relay_events`), then publishes."""
    redis_client = RedisClient(isolated_redis_url())
    try:
        deadline = asyncio.get_event_loop().time() + 2.0
        while True:
            _, count = (await redis_client.client.pubsub_numsub(channel))[0]
            if count >= 1:
                break
            if asyncio.get_event_loop().time() > deadline:
                raise AssertionError(f"channel {channel} never gained a subscriber within 2s")
            await asyncio.sleep(0.02)
        user_id = uuid.UUID(channel.rsplit(":", 1)[-1])
        await publish_event(redis_client, user_id=user_id, event_type=event_type, data=data)
    finally:
        await redis_client.close()


async def _publish_two(
    channel_a: str, data_a: dict, channel_b: str, data_b: dict, *, event_type: str
) -> None:
    """Same throwaway-instance discipline as above, but for the isolation
    test: waits for `channel_a`'s subscriber, then publishes to `channel_b`
    (the wrong user) before `channel_a` (the right one), so an isolation
    failure would show up as the wrong payload arriving first."""
    redis_client = RedisClient(isolated_redis_url())
    try:
        deadline = asyncio.get_event_loop().time() + 2.0
        while True:
            _, count = (await redis_client.client.pubsub_numsub(channel_a))[0]
            if count >= 1:
                break
            if asyncio.get_event_loop().time() > deadline:
                raise AssertionError(f"channel {channel_a} never gained a subscriber within 2s")
            await asyncio.sleep(0.02)
        user_b = uuid.UUID(channel_b.rsplit(":", 1)[-1])
        user_a = uuid.UUID(channel_a.rsplit(":", 1)[-1])
        await publish_event(redis_client, user_id=user_b, event_type=event_type, data=data_b)
        await publish_event(redis_client, user_id=user_a, event_type=event_type, data=data_a)
    finally:
        await redis_client.close()


async def _subscriber_count(channel: str) -> int:
    redis_client = RedisClient(isolated_redis_url())
    try:
        _, count = (await redis_client.client.pubsub_numsub(channel))[0]
        return count
    finally:
        await redis_client.close()


def test_mint_ticket_requires_authentication():
    with TestClient(app) as client:
        response = client.post("/api/v1/whatsapp/realtime/ticket")
    assert response.status_code == 401


def test_mint_ticket_returns_an_opaque_ticket():
    user_id = uuid.uuid4()
    with TestClient(app) as client:
        response = client.post("/api/v1/whatsapp/realtime/ticket", headers=_auth_header(user_id))

    assert response.status_code == 200
    data = response.json()["data"]
    assert isinstance(data["ticket"], str) and len(data["ticket"]) > 20
    assert data["expires_in"] == 30


def test_stream_rejects_connection_with_no_ticket():
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect("/api/v1/whatsapp/realtime/stream"):
                pass
    assert exc_info.value.code == 4401


def test_stream_rejects_connection_with_an_unknown_ticket():
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect("/api/v1/whatsapp/realtime/stream?ticket=not-a-real-ticket"):
                pass
    assert exc_info.value.code == 4401


def test_stream_accepts_a_valid_ticket_and_ticket_is_single_use():
    user_id = uuid.uuid4()
    with TestClient(app) as client:
        ticket = client.post("/api/v1/whatsapp/realtime/ticket", headers=_auth_header(user_id)).json()["data"][
            "ticket"
        ]

        with client.websocket_connect(f"/api/v1/whatsapp/realtime/stream?ticket={ticket}"):
            pass  # accepted without raising == success

        # Same ticket again — already consumed, must now be rejected.
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect(f"/api/v1/whatsapp/realtime/stream?ticket={ticket}"):
                pass
    assert exc_info.value.code == 4401


def test_stream_delivers_a_published_event_to_the_correct_user():
    user_id = uuid.uuid4()
    with TestClient(app) as client:
        ticket = client.post("/api/v1/whatsapp/realtime/ticket", headers=_auth_header(user_id)).json()["data"][
            "ticket"
        ]

        with client.websocket_connect(f"/api/v1/whatsapp/realtime/stream?ticket={ticket}") as ws:
            asyncio.run(
                _wait_until_subscribed_and_publish(
                    user_channel(user_id), event_type="message.created", data={"wa_message_id": "wamid.1"}
                )
            )
            received = json.loads(ws.receive_text())

    assert received == {"event": "message.created", "data": {"wa_message_id": "wamid.1"}}


def test_stream_never_delivers_another_users_event():
    user_a = uuid.uuid4()
    user_b = uuid.uuid4()
    with TestClient(app) as client:
        ticket_a = client.post("/api/v1/whatsapp/realtime/ticket", headers=_auth_header(user_a)).json()["data"][
            "ticket"
        ]

        with client.websocket_connect(f"/api/v1/whatsapp/realtime/stream?ticket={ticket_a}") as ws:
            asyncio.run(
                _publish_two(
                    user_channel(user_a),
                    {"wa_message_id": "should-arrive"},
                    user_channel(user_b),
                    {"wa_message_id": "should-not-arrive"},
                    event_type="message.created",
                )
            )
            received = json.loads(ws.receive_text())

    assert received["data"]["wa_message_id"] == "should-arrive"


def test_stream_unsubscribes_on_disconnect():
    user_id = uuid.uuid4()
    channel = user_channel(user_id)
    with TestClient(app) as client:
        ticket = client.post("/api/v1/whatsapp/realtime/ticket", headers=_auth_header(user_id)).json()["data"][
            "ticket"
        ]

        with client.websocket_connect(f"/api/v1/whatsapp/realtime/stream?ticket={ticket}"):
            assert asyncio.run(_wait_and_report_subscribed(channel)) >= 1

        # Context manager exit closed the socket — the server's cleanup
        # (pubsub.unsubscribe + aclose in _relay_events's finally) must
        # have already run by the time TestClient's close completes.
        count = asyncio.run(_subscriber_count(channel))
    assert count == 0


async def _wait_and_report_subscribed(channel: str) -> int:
    redis_client = RedisClient(isolated_redis_url())
    try:
        deadline = asyncio.get_event_loop().time() + 2.0
        while True:
            _, count = (await redis_client.client.pubsub_numsub(channel))[0]
            if count >= 1:
                return count
            if asyncio.get_event_loop().time() > deadline:
                raise AssertionError(f"channel {channel} never gained a subscriber within 2s")
            await asyncio.sleep(0.02)
    finally:
        await redis_client.close()

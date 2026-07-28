"""End-to-end test: checkout -> synthetic signed Razorpay webhook POST ->
`payment_outbox_worker.run_once()` -> subscription state reflects `ACTIVE`
-> both the granular event and `EntitlementChangedEvent` observed on a real
bound queue. Mirrors automation-service's comment-to-match E2E test.

Note: only one `TestClient(app)` context is opened. `TestClient`'s internal
portal thread runs its own event loop, separate from this test coroutine's;
reopening a second `TestClient` block after `payment_outbox_worker.run_once()`
(which reconnects the shared `rabbitmq_client` singleton on yet another loop)
proved unreliable, so the final state is checked directly via the
repository instead of a second round-trip through the API.
"""

import asyncio
import hashlib
import hmac
import json
import uuid

import httpx
import pytest
import redis as sync_redis
import respx
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.enums import BillingInterval, SubscriptionStatus
from app.models.plan import Plan
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.workers import payment_outbox_worker
from sendlo_shared.event_bus import BaseEvent, EventConsumer
from sendlo_shared.rabbitmq import RabbitMQClient
from sendlo_shared.security import create_access_token

BASE_URL = "https://api.razorpay.com/v1"
RABBITMQ_URL = "amqp://sendlo:sendlo@localhost:5672/"


@pytest.fixture(autouse=True)
def _reset_checkout_rate_limit():
    """Same reasoning as `test_checkout_api.py`'s fixture of the same name —
    `TestClient` always presents client IP "testclient", so the checkout
    rate limiter's Redis key accumulates across every test hitting this
    endpoint in the same 60s window."""
    client = sync_redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
    client.delete("ratelimit:checkout:testclient")
    yield


def _auth_header(user_id: uuid.UUID) -> dict[str, str]:
    settings = get_settings()
    token = create_access_token(
        subject=str(user_id), secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        session_id=str(uuid.uuid4()), issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


def _sign(body: bytes) -> str:
    secret = get_settings().razorpay_webhook_secret
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


@pytest.mark.asyncio
@respx.mock
async def test_checkout_to_activation_end_to_end():
    respx.post(f"{BASE_URL}/plans").mock(return_value=httpx.Response(200, json={"id": "plan_e2e"}))
    respx.post(f"{BASE_URL}/subscriptions").mock(
        return_value=httpx.Response(200, json={"id": f"sub_e2e_{uuid.uuid4().hex[:8]}", "short_url": "https://rzp.io/i/e2e"})
    )

    async with database.session_scope() as session:
        plan = await PlanRepository(session).create(
            Plan(slug=f"e2e-{uuid.uuid4().hex[:8]}", name="E2E Plan", amount=199900, currency="INR", billing_interval=BillingInterval.MONTHLY)
        )
    await database.dispose()

    user_id = uuid.uuid4()
    headers = _auth_header(user_id)

    # Bind an observer BEFORE anything happens, so we catch every event.
    observer = RabbitMQClient(RABBITMQ_URL)
    await observer.connect()
    consumer = EventConsumer(observer)
    received: list[BaseEvent] = []

    async def handler(event):
        received.append(event)

    await consumer.consume(
        queue_name=f"test-e2e-observer-{uuid.uuid4().hex[:8]}",
        routing_keys=["subscription.created", "subscription.activated", "entitlement.changed"],
        handler=handler,
    )

    with TestClient(app) as client:
        checkout_response = client.post("/api/v1/checkout/order", json={"plan_id": str(plan.id)}, headers=headers)
        assert checkout_response.status_code == 201
        provider_subscription_id = checkout_response.json()["data"]["provider_subscription_id"]

        # Still PENDING immediately after checkout — no webhook has arrived yet.
        pending_response = client.get("/api/v1/subscription", headers=headers)
        assert pending_response.json()["data"]["status"] == "PENDING"

        webhook_body = json.dumps(
            {"event": "subscription.authenticated", "payload": {"subscription": {"entity": {"id": provider_subscription_id}}}}
        ).encode()
        webhook_response = client.post(
            "/api/v1/webhook/razorpay", content=webhook_body,
            headers={"Content-Type": "application/json", "X-Razorpay-Signature": _sign(webhook_body)},
        )
        assert webhook_response.status_code == 200

        # Not yet activated — payment_outbox_worker hasn't run yet.
        still_pending_response = client.get("/api/v1/subscription", headers=headers)
        assert still_pending_response.json()["data"]["status"] == "PENDING"

    # `TestClient`'s internal portal thread runs its own event loop,
    # separate from this test coroutine's — both share the `database`
    # singleton engine, so a connection bound to the portal's loop must be
    # released before this coroutine's own loop reuses the same pool.
    await database.dispose()

    await payment_outbox_worker.rabbitmq_client.connect()
    processed = await payment_outbox_worker.run_once(settings=get_settings())
    assert processed >= 1
    await asyncio.sleep(0.5)
    await payment_outbox_worker.rabbitmq_client.close()
    await database.dispose()

    async with database.session_scope() as session:
        subscription = await SubscriptionRepository(session).get_by_provider_subscription_id(provider_subscription_id)
        assert subscription.status == SubscriptionStatus.ACTIVE
    await database.dispose()

    event_names = {e.event_name for e in received}
    assert "subscription.created" in event_names
    assert "subscription.activated" in event_names
    assert "entitlement.changed" in event_names

    await observer.close()

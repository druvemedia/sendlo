"""End-to-end test for the MANUAL renewal_mode path (Payment Service 2.0,
Phase 2): checkout(renewal_mode=MANUAL) -> synthetic signed `payment.captured`
webhook -> `payment_outbox_worker.run_once()` -> subscription reflects
`ACTIVE` with a computed `current_period_end` -> the full event set observed
on a real bound queue. Mirrors `test_e2e_checkout_to_activation.py`'s
(AUTO) shape exactly.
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
async def test_manual_checkout_to_activation_end_to_end():
    respx.post(f"{BASE_URL}/orders").mock(return_value=httpx.Response(200, json={"id": f"order_e2e_{uuid.uuid4().hex[:8]}"}))

    async with database.session_scope() as session:
        plan = await PlanRepository(session).create(
            Plan(slug=f"e2e-manual-{uuid.uuid4().hex[:8]}", name="E2E Manual Plan", amount=99900, currency="INR", billing_interval=BillingInterval.MONTHLY)
        )
    await database.dispose()

    user_id = uuid.uuid4()
    headers = _auth_header(user_id)

    observer = RabbitMQClient(RABBITMQ_URL)
    await observer.connect()
    consumer = EventConsumer(observer)
    received: list[BaseEvent] = []

    async def handler(event):
        received.append(event)

    await consumer.consume(
        queue_name=f"test-e2e-manual-observer-{uuid.uuid4().hex[:8]}",
        routing_keys=["subscription.created", "subscription.activated", "payment.succeeded", "entitlement.changed"],
        handler=handler,
    )

    with TestClient(app) as client:
        checkout_response = client.post(
            "/api/v1/checkout/order",
            json={"plan_id": str(plan.id), "renewal_mode": "MANUAL"},
            headers=headers,
        )
        assert checkout_response.status_code == 201
        data = checkout_response.json()["data"]
        assert data["checkout_type"] == "order"  # MANUAL uses the order widget, not a subscription redirect
        order_id = data["order_id"]
        subscription_id = data["subscription_id"]
        payment_id = data["payment_id"]

        pending_response = client.get("/api/v1/subscription", headers=headers)
        assert pending_response.json()["data"]["status"] == "PENDING"
        assert pending_response.json()["data"]["renewal_mode"] == "MANUAL"

        session_response = client.get(f"/api/v1/checkout/session/{payment_id}", headers=headers)
        assert session_response.json()["data"]["state"] == "CREATED"

        webhook_body = json.dumps(
            {
                "event": "payment.captured",
                "payload": {"payment": {"entity": {
                    "id": f"pay_e2e_{uuid.uuid4().hex[:8]}", "order_id": order_id,
                    "amount": plan.amount, "currency": "INR", "method": "card",
                }}},
            }
        ).encode()
        webhook_response = client.post(
            "/api/v1/webhook/razorpay", content=webhook_body,
            headers={"Content-Type": "application/json", "X-Razorpay-Signature": _sign(webhook_body)},
        )
        assert webhook_response.status_code == 200

        # Not yet activated — payment_outbox_worker hasn't run yet.
        still_pending = client.get("/api/v1/subscription", headers=headers)
        assert still_pending.json()["data"]["status"] == "PENDING"

    await database.dispose()

    await payment_outbox_worker.rabbitmq_client.connect()
    processed = await payment_outbox_worker.run_once(settings=get_settings())
    assert processed >= 1
    await asyncio.sleep(0.5)
    await payment_outbox_worker.rabbitmq_client.close()
    await database.dispose()

    async with database.session_scope() as session:
        subscription = await SubscriptionRepository(session).get_by_id(uuid.UUID(subscription_id))
        assert subscription.status == SubscriptionStatus.ACTIVE
        assert subscription.current_period_end is not None
        assert subscription.provider_subscription_id is None  # never a real Razorpay Subscription
    await database.dispose()

    event_names = {e.event_name for e in received}
    assert "subscription.created" in event_names
    assert "subscription.activated" in event_names
    assert "payment.succeeded" in event_names
    assert "entitlement.changed" in event_names

    await observer.close()

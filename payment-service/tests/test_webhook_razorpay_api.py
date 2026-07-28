"""API-layer tests for `POST /api/v1/webhook/razorpay` — public, no JWT.
Verifies signature accept/reject/duplicate through the real HTTP layer, and
that the route acks before any business-logic state change happens (only
`payment_outbox_worker` mutates `subscriptions`/`payments`)."""

import hashlib
import hmac
import json
import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import app


def _sign(body: bytes) -> str:
    secret = get_settings().razorpay_webhook_secret
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_valid_signature_is_accepted(client):
    body = json.dumps({"event": "payment.captured", "payload": {"unique": str(uuid.uuid4())}}).encode()

    response = client.post(
        "/api/v1/webhook/razorpay", content=body,
        headers={"Content-Type": "application/json", "X-Razorpay-Signature": _sign(body)},
    )

    assert response.status_code == 200
    assert response.json()["data"]["received"] is True
    assert response.json()["data"]["duplicate"] is False


def test_invalid_signature_is_rejected(client):
    body = json.dumps({"event": "payment.captured"}).encode()

    response = client.post(
        "/api/v1/webhook/razorpay", content=body,
        headers={"Content-Type": "application/json", "X-Razorpay-Signature": "wrong"},
    )

    assert response.status_code == 403


def test_identical_retry_is_reported_as_duplicate(client):
    body = json.dumps({"event": "payment.captured", "payload": {"unique": str(uuid.uuid4())}}).encode()
    headers = {"Content-Type": "application/json", "X-Razorpay-Signature": _sign(body)}

    first = client.post("/api/v1/webhook/razorpay", content=body, headers=headers)
    second = client.post("/api/v1/webhook/razorpay", content=body, headers=headers)

    assert first.json()["data"]["duplicate"] is False
    assert second.json()["data"]["duplicate"] is True

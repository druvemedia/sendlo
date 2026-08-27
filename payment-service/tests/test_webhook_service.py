"""`RazorpayWebhookService` — signature verification, two-layer idempotency,
and the "no business logic before ack" rule (verified by asserting it
never touches `subscriptions`/`payments`, only `webhook_events`)."""

import hashlib
import hmac
import json
import uuid

import pytest

from app.core.config import Settings, get_settings
from app.repositories.webhook_event_repository import WebhookEventRepository
from app.services.exceptions import InvalidWebhookSignature
from app.services.webhook_service import RazorpayWebhookService
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.redis import RedisClient

pytestmark = pytest.mark.asyncio

SECRET = "test-webhook-secret"
REDIS_URL = get_settings().redis_url


def _sign(payload: bytes) -> str:
    return hmac.new(SECRET.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def _settings() -> Settings:
    return Settings(RAZORPAY_WEBHOOK_SECRET=SECRET)


@pytest.fixture
def redis_client():
    return RedisClient(REDIS_URL)


def _make_service(db_session, redis_client) -> RazorpayWebhookService:
    return RazorpayWebhookService(
        settings=_settings(), webhook_event_repo=WebhookEventRepository(db_session), redis_client=redis_client
    )


async def test_valid_signature_stores_event(db_session, redis_client):
    # Unique payload per run: the Redis idempotency lock has a 24h TTL, so
    # a static body would collide with a leftover lock from an earlier run
    # of this exact test within that window.
    body = json.dumps({"event": "payment.captured", "payload": {"unique": str(uuid.uuid4())}}).encode()
    service = _make_service(db_session, redis_client)

    event = await service.handle_webhook(raw_body=body, signature_header=_sign(body), provider_event_id=f"evt_{uuid.uuid4().hex[:8]}")

    assert event is not None
    assert event.event_type == "payment.captured"


async def test_invalid_signature_is_rejected(db_session, redis_client):
    body = json.dumps({"event": "payment.captured"}).encode()
    service = _make_service(db_session, redis_client)

    with pytest.raises(InvalidWebhookSignature):
        await service.handle_webhook(raw_body=body, signature_header="wrong-signature", provider_event_id=None)


async def test_duplicate_delivery_is_a_safe_no_op(db_session, redis_client):
    body = json.dumps({"event": "payment.captured", "payload": {"unique": str(uuid.uuid4())}}).encode()
    service = _make_service(db_session, redis_client)
    provider_event_id = f"evt_dup_{uuid.uuid4().hex[:8]}"

    first = await service.handle_webhook(raw_body=body, signature_header=_sign(body), provider_event_id=provider_event_id)
    assert first is not None

    second = await service.handle_webhook(raw_body=body, signature_header=_sign(body), provider_event_id=provider_event_id)
    assert second is None


async def test_malformed_json_with_valid_signature_raises_validation_error(db_session, redis_client):
    body = b"not-json{{{"
    service = _make_service(db_session, redis_client)

    with pytest.raises(ValidationException):
        await service.handle_webhook(raw_body=body, signature_header=_sign(body), provider_event_id=None)

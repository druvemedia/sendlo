"""Tests for `MetaWebhookService`, run against the real (migrated) `webhook`
schema and real Redis (idempotency locks are actual Redis state, not
mocked — see the auth-service test-isolation lesson from Milestone 3).
"""

import hashlib
import hmac
import json

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.repositories.event_repository import EventRepository
from app.services.webhook_service import MetaWebhookService
from sendlo_shared.exceptions import ForbiddenException
from sendlo_shared.redis import RedisClient

APP_SECRET = "test-webhook-secret"
VERIFY_TOKEN = "test-verify-token"


def _sign(body: bytes) -> str:
    digest = hmac.new(APP_SECRET.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _make_settings():
    return get_settings().model_copy(
        update={"meta_app_secret": APP_SECRET, "meta_verify_token": VERIFY_TOKEN}
    )


@pytest_asyncio.fixture(autouse=True)
async def _flush_redis():
    """Idempotency locks are real Redis keys — flush so fingerprint-based
    dedup in one test can't bleed into another (same lesson as
    auth-service's rate-limit test-isolation fix in Milestone 3).
    """
    client = RedisClient(get_settings().redis_url)
    await client.client.flushdb()
    yield
    await client.close()


def _make_service(db_session) -> MetaWebhookService:
    return MetaWebhookService(
        settings=_make_settings(),
        event_repo=EventRepository(db_session),
        redis_client=RedisClient(get_settings().redis_url),
    )


def _payload(comment_id: str, page_id: str = "page-1") -> dict:
    return {
        "object": "instagram",
        "entry": [
            {
                "id": page_id,
                "time": 1700000000,
                "changes": [
                    {
                        "field": "comments",
                        "value": {
                            "id": comment_id,
                            "text": "link",
                            "from": {"id": "commenter-1"},
                            "media": {"id": "media-1"},
                        },
                    }
                ],
            }
        ],
    }


def test_verify_challenge_returns_challenge_on_match():
    service = _make_service(db_session=None)
    result = service.verify_challenge(mode="subscribe", verify_token=VERIFY_TOKEN, challenge="abc123")
    assert result == "abc123"


def test_verify_challenge_rejects_wrong_token():
    service = _make_service(db_session=None)
    with pytest.raises(ForbiddenException):
        service.verify_challenge(mode="subscribe", verify_token="wrong-token", challenge="abc123")


def test_verify_challenge_rejects_wrong_mode():
    service = _make_service(db_session=None)
    with pytest.raises(ForbiddenException):
        service.verify_challenge(mode="unsubscribe", verify_token=VERIFY_TOKEN, challenge="abc123")


@pytest.mark.asyncio
async def test_valid_signed_comment_is_stored(db_session):
    service = _make_service(db_session)
    body = json.dumps(_payload("comment-valid-1")).encode("utf-8")

    events = await service.handle_comment_webhooks(raw_body=body, signature_header=_sign(body))

    assert len(events) == 1
    assert events[0].comment_id == "comment-valid-1"
    assert events[0].comment_text == "link"


@pytest.mark.asyncio
async def test_invalid_signature_is_rejected(db_session):
    service = _make_service(db_session)
    body = json.dumps(_payload("comment-bad-sig")).encode("utf-8")

    with pytest.raises(ForbiddenException):
        await service.handle_comment_webhooks(raw_body=body, signature_header="sha256=deadbeef")


@pytest.mark.asyncio
async def test_retried_delivery_is_deduped_via_redis(db_session):
    service = _make_service(db_session)
    body = json.dumps(_payload("comment-retry-1")).encode("utf-8")
    signature = _sign(body)

    first = await service.handle_comment_webhooks(raw_body=body, signature_header=signature)
    second = await service.handle_comment_webhooks(raw_body=body, signature_header=signature)

    assert len(first) == 1
    assert len(second) == 0  # deduped — Meta still gets a 200, just no new row


def _message_payload(message_id: str, sender_id: str = "sender-1", page_id: str = "page-1") -> dict:
    return {
        "object": "instagram",
        "entry": [
            {
                "id": page_id,
                "time": 1700000000,
                "messaging": [
                    {
                        "sender": {"id": sender_id},
                        "recipient": {"id": page_id},
                        "timestamp": 1700000000,
                        "message": {"mid": message_id, "text": "yes please"},
                    }
                ],
            }
        ],
    }


@pytest.mark.asyncio
async def test_valid_signed_message_is_stored(db_session):
    service = _make_service(db_session)
    body = json.dumps(_message_payload("mid-valid-1")).encode("utf-8")

    events = await service.handle_message_webhooks(raw_body=body, signature_header=_sign(body))

    assert len(events) == 1
    assert events[0].meta_message_id == "mid-valid-1"
    assert events[0].message_text == "yes please"
    assert events[0].sender_instagram_id == "sender-1"


@pytest.mark.asyncio
async def test_invalid_signature_is_rejected_for_messages(db_session):
    service = _make_service(db_session)
    body = json.dumps(_message_payload("mid-bad-sig")).encode("utf-8")

    with pytest.raises(ForbiddenException):
        await service.handle_message_webhooks(raw_body=body, signature_header="sha256=deadbeef")


@pytest.mark.asyncio
async def test_retried_message_delivery_is_deduped_via_redis(db_session):
    service = _make_service(db_session)
    body = json.dumps(_message_payload("mid-retry-1")).encode("utf-8")
    signature = _sign(body)

    first = await service.handle_message_webhooks(raw_body=body, signature_header=signature)
    second = await service.handle_message_webhooks(raw_body=body, signature_header=signature)

    assert len(first) == 1
    assert len(second) == 0


@pytest.mark.asyncio
async def test_echo_message_is_not_stored(db_session):
    service = _make_service(db_session)
    payload = {
        "object": "instagram",
        "entry": [
            {
                "id": "page-1",
                "time": 1700000000,
                "messaging": [
                    {
                        "sender": {"id": "page-1"},
                        "recipient": {"id": "sender-1"},
                        "message": {"mid": "mid-echo-1", "text": "hi", "is_echo": True},
                    }
                ],
            }
        ],
    }
    body = json.dumps(payload).encode("utf-8")

    events = await service.handle_message_webhooks(raw_body=body, signature_header=_sign(body))

    assert events == []


def _postback_payload(postback_mid: str, sender_id: str = "sender-1", page_id: str = "page-1") -> dict:
    return {
        "object": "instagram",
        "entry": [
            {
                "id": page_id,
                "time": 1700000000,
                "messaging": [
                    {
                        "sender": {"id": sender_id},
                        "recipient": {"id": page_id},
                        "timestamp": 1700000000,
                        "postback": {
                            "mid": postback_mid,
                            "title": "I've Followed You",
                            "payload": "confirm_follow",
                        },
                    }
                ],
            }
        ],
    }


@pytest.mark.asyncio
async def test_valid_signed_postback_is_stored(db_session):
    service = _make_service(db_session)
    body = json.dumps(_postback_payload("mid-postback-valid-1")).encode("utf-8")

    events = await service.handle_postback_webhooks(raw_body=body, signature_header=_sign(body))

    assert len(events) == 1
    assert events[0].postback_mid == "mid-postback-valid-1"
    assert events[0].postback_title == "I've Followed You"
    assert events[0].postback_payload == "confirm_follow"
    assert events[0].sender_instagram_id == "sender-1"


@pytest.mark.asyncio
async def test_invalid_signature_is_rejected_for_postbacks(db_session):
    service = _make_service(db_session)
    body = json.dumps(_postback_payload("mid-postback-bad-sig")).encode("utf-8")

    with pytest.raises(ForbiddenException):
        await service.handle_postback_webhooks(raw_body=body, signature_header="sha256=deadbeef")


@pytest.mark.asyncio
async def test_retried_postback_delivery_is_deduped_via_redis(db_session):
    service = _make_service(db_session)
    body = json.dumps(_postback_payload("mid-postback-retry-1")).encode("utf-8")
    signature = _sign(body)

    first = await service.handle_postback_webhooks(raw_body=body, signature_header=signature)
    second = await service.handle_postback_webhooks(raw_body=body, signature_header=signature)

    assert len(first) == 1
    assert len(second) == 0


@pytest.mark.asyncio
async def test_batched_payload_creates_one_event_per_comment(db_session):
    service = _make_service(db_session)
    payload = {
        "object": "instagram",
        "entry": [
            {
                "id": "page-1",
                "time": 1700000000,
                "changes": [
                    {
                        "field": "comments",
                        "value": {"id": "batch-a", "text": "link", "from": {"id": "u1"}, "media": {"id": "m1"}},
                    },
                    {
                        "field": "comments",
                        "value": {"id": "batch-b", "text": "link please", "from": {"id": "u2"}, "media": {"id": "m1"}},
                    },
                ],
            }
        ],
    }
    body = json.dumps(payload).encode("utf-8")

    events = await service.handle_comment_webhooks(raw_body=body, signature_header=_sign(body))

    assert {e.comment_id for e in events} == {"batch-a", "batch-b"}


def _whatsapp_message_payload(
    wa_message_id: str, *, contact_wa_id: str = "15559998888", phone_number_id: str = "phone-abc"
) -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "waba-1",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"display_phone_number": "15550001111", "phone_number_id": phone_number_id},
                            "contacts": [{"profile": {"name": "Jane Doe"}, "wa_id": contact_wa_id}],
                            "messages": [
                                {
                                    "from": contact_wa_id,
                                    "id": wa_message_id,
                                    "timestamp": "1700000000",
                                    "type": "text",
                                    "text": {"body": "Hi, is this available?"},
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }


@pytest.mark.asyncio
async def test_valid_signed_whatsapp_message_is_stored(db_session):
    service = _make_service(db_session)
    body = json.dumps(_whatsapp_message_payload("wamid.valid-1")).encode("utf-8")

    events = await service.handle_whatsapp_message_webhooks(raw_body=body, signature_header=_sign(body))

    assert len(events) == 1
    assert events[0].whatsapp_message_id == "wamid.valid-1"
    assert events[0].whatsapp_message_text == "Hi, is this available?"
    assert events[0].whatsapp_contact_wa_id == "15559998888"
    assert events[0].whatsapp_contact_name == "Jane Doe"
    assert events[0].whatsapp_phone_number_id == "phone-abc"
    assert events[0].meta_field == "whatsapp_messages"


@pytest.mark.asyncio
async def test_invalid_signature_is_rejected_for_whatsapp_messages(db_session):
    service = _make_service(db_session)
    body = json.dumps(_whatsapp_message_payload("wamid.bad-sig")).encode("utf-8")

    with pytest.raises(ForbiddenException):
        await service.handle_whatsapp_message_webhooks(raw_body=body, signature_header="sha256=deadbeef")


@pytest.mark.asyncio
async def test_retried_whatsapp_message_delivery_is_deduped_via_redis(db_session):
    """Meta retries the byte-identical payload — the Redis fast-path must
    catch it, same as every other pipeline."""
    service = _make_service(db_session)
    body = json.dumps(_whatsapp_message_payload("wamid.retry-1")).encode("utf-8")
    signature = _sign(body)

    first = await service.handle_whatsapp_message_webhooks(raw_body=body, signature_header=signature)
    second = await service.handle_whatsapp_message_webhooks(raw_body=body, signature_header=signature)

    assert len(first) == 1
    assert len(second) == 0


@pytest.mark.asyncio
async def test_whatsapp_duplicate_survives_a_redis_flush_via_db_constraint(db_session):
    """Redis said 'new' (because it was flushed between deliveries) but the
    DB's conditional unique index on whatsapp_message_id must still catch
    the true duplicate — same defense-in-depth already proven for comments/
    messages/postbacks."""
    service = _make_service(db_session)
    body = json.dumps(_whatsapp_message_payload("wamid.db-catch-1")).encode("utf-8")
    signature = _sign(body)

    first = await service.handle_whatsapp_message_webhooks(raw_body=body, signature_header=signature)
    await RedisClient(get_settings().redis_url).client.flushdb()
    second = await service.handle_whatsapp_message_webhooks(raw_body=body, signature_header=signature)

    assert len(first) == 1
    assert len(second) == 0


@pytest.mark.asyncio
async def test_malformed_whatsapp_payload_does_not_raise(db_session):
    """A `changes[]` item with no `messages`/`statuses` at all (or missing
    fields throughout) must be safely ignored, not crash the handler."""
    service = _make_service(db_session)
    payload = {
        "object": "whatsapp_business_account",
        "entry": [{"id": "waba-1", "changes": [{"field": "messages", "value": {}}]}],
    }
    body = json.dumps(payload).encode("utf-8")

    events = await service.handle_whatsapp_message_webhooks(raw_body=body, signature_header=_sign(body))

    assert events == []


@pytest.mark.asyncio
async def test_batched_whatsapp_payload_creates_one_event_per_message(db_session):
    service = _make_service(db_session)
    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "waba-1",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "metadata": {"phone_number_id": "phone-abc"},
                            "contacts": [
                                {"profile": {"name": "A"}, "wa_id": "wa-a"},
                                {"profile": {"name": "B"}, "wa_id": "wa-b"},
                            ],
                            "messages": [
                                {"from": "wa-a", "id": "wamid.batch-a", "timestamp": "1700000000", "type": "text", "text": {"body": "hi"}},
                                {"from": "wa-b", "id": "wamid.batch-b", "timestamp": "1700000001", "type": "text", "text": {"body": "hey"}},
                            ],
                        },
                    }
                ],
            }
        ],
    }
    body = json.dumps(payload).encode("utf-8")

    events = await service.handle_whatsapp_message_webhooks(raw_body=body, signature_header=_sign(body))

    assert {e.whatsapp_message_id for e in events} == {"wamid.batch-a", "wamid.batch-b"}


def _whatsapp_status_payload(wa_message_id: str, status: str, *, phone_number_id: str = "phone-abc") -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "waba-1",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "metadata": {"phone_number_id": phone_number_id},
                            "statuses": [
                                {"id": wa_message_id, "status": status, "timestamp": "1700000010"}
                            ],
                        },
                    }
                ],
            }
        ],
    }


@pytest.mark.asyncio
async def test_valid_signed_whatsapp_status_is_stored(db_session):
    service = _make_service(db_session)
    body = json.dumps(_whatsapp_status_payload("wamid.status-valid-1", "delivered")).encode("utf-8")

    events = await service.handle_whatsapp_status_webhooks(raw_body=body, signature_header=_sign(body))

    assert len(events) == 1
    assert events[0].whatsapp_message_id == "wamid.status-valid-1"
    assert events[0].whatsapp_status == "delivered"
    assert events[0].meta_field == "whatsapp_statuses"


@pytest.mark.asyncio
async def test_invalid_signature_is_rejected_for_whatsapp_statuses(db_session):
    service = _make_service(db_session)
    body = json.dumps(_whatsapp_status_payload("wamid.status-bad-sig", "sent")).encode("utf-8")

    with pytest.raises(ForbiddenException):
        await service.handle_whatsapp_status_webhooks(raw_body=body, signature_header="sha256=deadbeef")


@pytest.mark.asyncio
async def test_retried_whatsapp_status_delivery_is_deduped_via_redis(db_session):
    service = _make_service(db_session)
    body = json.dumps(_whatsapp_status_payload("wamid.status-retry-1", "read")).encode("utf-8")
    signature = _sign(body)

    first = await service.handle_whatsapp_status_webhooks(raw_body=body, signature_header=signature)
    second = await service.handle_whatsapp_status_webhooks(raw_body=body, signature_header=signature)

    assert len(first) == 1
    assert len(second) == 0


@pytest.mark.asyncio
async def test_same_message_id_different_status_values_are_both_stored(db_session):
    """The natural key for a status event is (wa_message_id, status), not
    wa_message_id alone — sent/delivered/read for the SAME message are
    three distinct, all-valid rows, not duplicates of each other."""
    service = _make_service(db_session)
    sent_body = json.dumps(_whatsapp_status_payload("wamid.progression-1", "sent")).encode("utf-8")
    delivered_body = json.dumps(_whatsapp_status_payload("wamid.progression-1", "delivered")).encode("utf-8")

    sent_events = await service.handle_whatsapp_status_webhooks(raw_body=sent_body, signature_header=_sign(sent_body))
    delivered_events = await service.handle_whatsapp_status_webhooks(
        raw_body=delivered_body, signature_header=_sign(delivered_body)
    )

    assert len(sent_events) == 1
    assert len(delivered_events) == 1


@pytest.mark.asyncio
async def test_whatsapp_status_duplicate_survives_a_redis_flush_via_db_constraint(db_session):
    service = _make_service(db_session)
    body = json.dumps(_whatsapp_status_payload("wamid.status-db-catch-1", "read")).encode("utf-8")
    signature = _sign(body)

    first = await service.handle_whatsapp_status_webhooks(raw_body=body, signature_header=signature)
    await RedisClient(get_settings().redis_url).client.flushdb()
    second = await service.handle_whatsapp_status_webhooks(raw_body=body, signature_header=signature)

    assert len(first) == 1
    assert len(second) == 0


@pytest.mark.asyncio
async def test_failed_status_captures_error_reason(db_session):
    service = _make_service(db_session)
    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "waba-1",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "metadata": {"phone_number_id": "phone-abc"},
                            "statuses": [
                                {
                                    "id": "wamid.failed-1",
                                    "status": "failed",
                                    "timestamp": "1700000030",
                                    "errors": [{"code": 131047, "title": "Re-engagement message"}],
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }
    body = json.dumps(payload).encode("utf-8")

    events = await service.handle_whatsapp_status_webhooks(raw_body=body, signature_header=_sign(body))

    assert events[0].whatsapp_failed_reason == "Re-engagement message"


@pytest.mark.asyncio
async def test_malformed_whatsapp_status_payload_does_not_raise(db_session):
    service = _make_service(db_session)
    payload = {
        "object": "whatsapp_business_account",
        "entry": [{"id": "waba-1", "changes": [{"field": "messages", "value": {}}]}],
    }
    body = json.dumps(payload).encode("utf-8")

    events = await service.handle_whatsapp_status_webhooks(raw_body=body, signature_header=_sign(body))

    assert events == []

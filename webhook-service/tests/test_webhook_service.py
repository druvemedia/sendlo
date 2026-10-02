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
from app.services.webhook_service import MetaWebhookService, _fingerprint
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
    """WA-1 (C1): the Redis fast path only ever marks a fingerprint AFTER
    `finalize()`'s own commit — without calling it here (as a real request
    would, exactly once, via `POST /webhook`), nothing would ever be in
    Redis and this test would silently start exercising the DB-constraint
    fallback instead of what its name claims to test. See
    `MetaWebhookService`'s module docstring.
    """
    service = _make_service(db_session)
    body = json.dumps(_payload("comment-retry-1")).encode("utf-8")
    signature = _sign(body)

    first = await service.handle_comment_webhooks(raw_body=body, signature_header=signature)
    await service.finalize(first)
    fingerprint = first[0].payload_fingerprint
    assert await service._redis.client.get(f"idempotency:webhook_event:{fingerprint}") is not None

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
    """See `test_retried_delivery_is_deduped_via_redis`'s docstring for why
    `finalize()` must be called here for this to genuinely exercise the
    Redis fast path (WA-1, C1)."""
    service = _make_service(db_session)
    body = json.dumps(_message_payload("mid-retry-1")).encode("utf-8")
    signature = _sign(body)

    first = await service.handle_message_webhooks(raw_body=body, signature_header=signature)
    await service.finalize(first)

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
    """See `test_retried_delivery_is_deduped_via_redis`'s docstring (WA-1, C1)."""
    service = _make_service(db_session)
    body = json.dumps(_postback_payload("mid-postback-retry-1")).encode("utf-8")
    signature = _sign(body)

    first = await service.handle_postback_webhooks(raw_body=body, signature_header=signature)
    await service.finalize(first)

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


# --- WA-1 (C1): webhook dedup durability -----------------------------------
#
# These test the actual fix, not just its externally-visible outcome (the
# `_is_deduped_via_redis` tests above already cover that): Redis must never
# be able to cause a durably-processed event to be silently lost, and a
# Redis outage must never be able to fail ingestion at all. Uses a
# comment payload (any event type would do — the fix is shared code) with a
# controlled failure injected via monkeypatching, not real infra outages.


@pytest.mark.asyncio
async def test_db_failure_other_than_integrity_error_never_marks_redis(db_session, monkeypatch):
    """If the DB insert raises something other than `IntegrityError` (a
    connection drop, a transient error), the fingerprint must never be
    marked in Redis — before this fix, it already had been (the claim
    happened BEFORE the insert), so a retry was silently swallowed for 24h
    with nothing ever persisted. This is the audit's core C1 finding."""
    service = _make_service(db_session)
    body = json.dumps(_payload("comment-db-fail-1")).encode("utf-8")
    signature = _sign(body)

    real_create_if_not_duplicate = EventRepository.create_if_not_duplicate

    async def _boom(self, **kwargs):
        raise RuntimeError("simulated transient DB error")

    monkeypatch.setattr(EventRepository, "create_if_not_duplicate", _boom)

    with pytest.raises(RuntimeError):
        await service.handle_comment_webhooks(raw_body=body, signature_header=signature)

    # A real request never reaches `finalize()` when a handler raises (the
    # route's exception propagates first) — nothing should be marked.
    fingerprint = _fingerprint(_payload("comment-db-fail-1")["entry"][0]["changes"][0])
    probe = RedisClient(get_settings().redis_url)
    assert await probe.client.get(f"idempotency:webhook_event:{fingerprint}") is None

    # The retry (DB working again) must succeed and actually create the row
    # — not be silently skipped.
    monkeypatch.setattr(EventRepository, "create_if_not_duplicate", real_create_if_not_duplicate)
    events = await service.handle_comment_webhooks(raw_body=body, signature_header=signature)
    assert len(events) == 1


@pytest.mark.asyncio
async def test_whole_request_rollback_does_not_leave_an_earlier_items_fingerprint_marked(db_session, monkeypatch):
    """A batched POST where item 2 fails must not leave item 1's fingerprint
    marked in Redis either — the whole shared session/transaction rolls
    back, undoing item 1's flush too, so item 1 must be safely re-creatable
    on retry, not silently skipped."""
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
                        "value": {"id": "rollback-a", "text": "ok", "from": {"id": "u1"}, "media": {"id": "m1"}},
                    },
                    {
                        "field": "comments",
                        "value": {"id": "rollback-b", "text": "boom", "from": {"id": "u2"}, "media": {"id": "m1"}},
                    },
                ],
            }
        ],
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body)

    real_create_if_not_duplicate = EventRepository.create_if_not_duplicate

    async def _fail_on_second_item(self, *, comment_text=None, **kwargs):
        if comment_text == "boom":
            raise RuntimeError("simulated failure on the second item")
        return await real_create_if_not_duplicate(self, comment_text=comment_text, **kwargs)

    monkeypatch.setattr(EventRepository, "create_if_not_duplicate", _fail_on_second_item)

    with pytest.raises(RuntimeError):
        await service.handle_comment_webhooks(raw_body=body, signature_header=signature)

    # In production, `get_db()`'s exception handler
    # (`sendlo_shared.database.Database.get_session`) rolls the whole
    # session back the moment the route's exception propagates — undoing
    # item 1's already-flushed SAVEPOINT insert along with everything else,
    # since `finalize()`'s commit was never reached. Reproduce that same
    # boundary explicitly here; without it, the raw `db_session` fixture
    # would leave item 1's flush sitting uncommitted-but-visible for the
    # rest of this test, which doesn't match what a real second HTTP
    # request would ever see.
    await db_session.rollback()

    fingerprint_a = _fingerprint(payload["entry"][0]["changes"][0])
    probe = RedisClient(get_settings().redis_url)
    assert await probe.client.get(f"idempotency:webhook_event:{fingerprint_a}") is None

    monkeypatch.setattr(EventRepository, "create_if_not_duplicate", real_create_if_not_duplicate)
    events = await service.handle_comment_webhooks(raw_body=body, signature_header=signature)
    assert {e.comment_id for e in events} == {"rollback-a", "rollback-b"}


@pytest.mark.asyncio
async def test_redis_pre_check_failure_falls_through_to_the_db_path(db_session, monkeypatch):
    """A Redis outage on the read side must degrade to a DB attempt, not
    fail ingestion — before this fix, `acquire_idempotency_lock`'s
    exception was uncaught and 500'd the whole request."""
    redis_client = RedisClient(get_settings().redis_url)

    async def _broken_get(*args, **kwargs):
        raise ConnectionError("simulated Redis outage")

    monkeypatch.setattr(redis_client.client, "get", _broken_get)

    service = MetaWebhookService(
        settings=_make_settings(), event_repo=EventRepository(db_session), redis_client=redis_client
    )
    body = json.dumps(_payload("comment-redis-precheck-down-1")).encode("utf-8")

    events = await service.handle_comment_webhooks(raw_body=body, signature_header=_sign(body))

    assert len(events) == 1


@pytest.mark.asyncio
async def test_redis_post_commit_marking_failure_does_not_fail_the_request(db_session, monkeypatch):
    """A Redis outage on the write side (the post-commit marker) must not
    fail an already-durably-committed request — `finalize()`'s Redis step
    is best-effort only."""
    redis_client = RedisClient(get_settings().redis_url)

    async def _broken_set(*args, **kwargs):
        raise ConnectionError("simulated Redis outage")

    monkeypatch.setattr(redis_client.client, "set", _broken_set)

    service = MetaWebhookService(
        settings=_make_settings(), event_repo=EventRepository(db_session), redis_client=redis_client
    )
    body = json.dumps(_payload("comment-redis-postcommit-down-1")).encode("utf-8")

    events = await service.handle_comment_webhooks(raw_body=body, signature_header=_sign(body))
    await service.finalize(events)  # must not raise despite the broken Redis write

    assert len(events) == 1
    stored = await EventRepository(db_session).get_by_comment_id("comment-redis-postcommit-down-1")
    assert stored is not None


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
    catch it, same as every other pipeline. `finalize()` must run first
    (WA-1, C1) — see `test_retried_delivery_is_deduped_via_redis`'s
    docstring — since the Redis marker is only ever written there."""
    service = _make_service(db_session)
    body = json.dumps(_whatsapp_message_payload("wamid.retry-1")).encode("utf-8")
    signature = _sign(body)

    first = await service.handle_whatsapp_message_webhooks(raw_body=body, signature_header=signature)
    await service.finalize(first)

    second = await service.handle_whatsapp_message_webhooks(raw_body=body, signature_header=signature)

    assert len(first) == 1
    assert len(second) == 0


@pytest.mark.asyncio
async def test_whatsapp_duplicate_survives_a_redis_flush_via_db_constraint(db_session):
    """Even once Redis genuinely holds the marker (via `finalize()`), a
    flush before the retry must still be caught by the DB's conditional
    unique index on whatsapp_message_id — same defense-in-depth already
    proven for comments/messages/postbacks."""
    service = _make_service(db_session)
    body = json.dumps(_whatsapp_message_payload("wamid.db-catch-1")).encode("utf-8")
    signature = _sign(body)

    first = await service.handle_whatsapp_message_webhooks(raw_body=body, signature_header=signature)
    await service.finalize(first)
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
    """See `test_retried_delivery_is_deduped_via_redis`'s docstring (WA-1, C1)."""
    service = _make_service(db_session)
    body = json.dumps(_whatsapp_status_payload("wamid.status-retry-1", "read")).encode("utf-8")
    signature = _sign(body)

    first = await service.handle_whatsapp_status_webhooks(raw_body=body, signature_header=signature)
    await service.finalize(first)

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
    await service.finalize(first)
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

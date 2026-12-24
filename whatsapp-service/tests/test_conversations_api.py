"""API-layer tests for `/api/v1/whatsapp/conversations/*` (Phase 1C), run
against the real app (real Postgres/Redis) with the FastAPI lifespan
triggered — real, non-rolled-back DB, same posture as webhook-service's
`test_webhook_api.py`/instagram-service's `test_status_api.py`. The Cloud
API boundary is swapped for `FakeWhatsAppClient` via
`app.dependency_overrides`, same pattern those files use for their own
external boundaries.

Any test that seeds data does so via `_seed()` (its own `asyncio.run` loop,
disposing the shared `database` engine before that loop closes) and only
opens a `TestClient` afterward — an engine connection opened on one loop
and then checked out again on `TestClient`'s own (different) loop is
rejected outright by asyncpg. Same class of cross-event-loop conflict
`test_outbox_worker.py`'s fixture documents for worker singletons.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_conversation_service
from app.core.config import get_settings
from app.db.session import database, get_db
from app.main import app
from app.models.enums import MessageDirection, OutboundSendStatus, SendFailureCategory
from app.repositories.conversation_message_repository import ConversationMessageRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.repositories.whatsapp_outbound_send_repository import WhatsAppOutboundSendRepository
from app.services.conversation_service import ConversationService
from sendlo_shared.redis import RedisClient
from sendlo_shared.security import create_access_token
from tests.fake_whatsapp_client import FakeWhatsAppClient
from tests.redis_test_utils import isolated_redis_url

_LEAKY_TOKEN = "a-real-looking-fake-token-that-must-never-leak"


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
def _override_conversation_service():
    """Real repos against the real DB, fake Cloud API — the only external
    boundary this test suite doesn't hit for real (no live Meta server
    available, same posture as every other service's API tests)."""
    fake_client = FakeWhatsAppClient()
    redis_client = RedisClient(isolated_redis_url())

    def override(db: AsyncSession = Depends(get_db)) -> ConversationService:
        return ConversationService(
            session=db,
            accounts_repo=WhatsAppAccountRepository(db),
            conversations_repo=ConversationRepository(db),
            messages_repo=ConversationMessageRepository(db),
            whatsapp_client=fake_client,
            redis_client=redis_client,
            # H3-5-B: queue_outbound_send needs this; every other existing
            # route/method is unaffected by its presence.
            outbound_sends_repo=WhatsAppOutboundSendRepository(db),
        )

    app.dependency_overrides[get_conversation_service] = override
    yield fake_client
    app.dependency_overrides.pop(get_conversation_service, None)


async def _seed_conversation_with_messages(
    *, user_id: uuid.UUID | None = None, message_count: int = 1
) -> tuple[uuid.UUID, uuid.UUID]:
    """Returns (user_id, conversation_id). Real, committed rows (this file
    hits the live DB, not a rollback fixture) — unique ids per call keep
    concurrent test runs from colliding. Pass `user_id` to seed a second,
    independent account/conversation owned by an already-known user (e.g.
    for a same-user, different-conversation idempotency-conflict test)."""
    async with database.session_scope() as session:
        account = await WhatsAppAccountRepository(session).upsert_by_phone_number_id(
            user_id=user_id or uuid.uuid4(),
            waba_id=f"waba-{uuid.uuid4().hex[:8]}",
            phone_number_id=f"phone-{uuid.uuid4().hex[:8]}",
            access_token=_LEAKY_TOKEN,
            display_phone_number="+1 555-010-0000",
            verified_name="Fake Business",
        )
        conversation = await ConversationRepository(session).get_or_create(
            user_id=account.user_id,
            whatsapp_account_id=account.id,
            contact_wa_id=f"1555{uuid.uuid4().hex[:7]}",
            contact_name="Jane Doe",
        )
        for i in range(message_count):
            await ConversationMessageRepository(session).create_if_not_duplicate(
                conversation_id=conversation.id,
                direction=MessageDirection.INBOUND,
                wa_message_id=f"wamid-{uuid.uuid4().hex[:8]}",
                message_type="text",
                text_body=f"message {i}",
                payload={},
                occurred_at=datetime(2026, 1, 1 + i, tzinfo=timezone.utc),
            )
        await ConversationRepository(session).touch_last_message_at(
            conversation, occurred_at=datetime(2026, 1, 1 + message_count, tzinfo=timezone.utc)
        )
        return account.user_id, conversation.id


def _seed(*, user_id: uuid.UUID | None = None, message_count: int = 1) -> tuple[uuid.UUID, uuid.UUID]:
    """Runs `_seed_conversation_with_messages` in its own event loop (via
    `asyncio.run`), then disposes the shared `database` engine before that
    loop closes — otherwise a connection opened on this loop sits in the
    pool and gets checked out again by `TestClient`'s own (different) loop
    right after, which asyncpg rejects outright. Same "dispose after a
    loop-bound use" pattern `test_outbox_worker.py`'s fixture already
    documents for the identical reason.
    """

    async def _run():
        result = await _seed_conversation_with_messages(user_id=user_id, message_count=message_count)
        await database.dispose()
        return result

    return asyncio.run(_run())


async def _create_outbound_send_with_status(
    *, conversation_id: uuid.UUID, user_id: uuid.UUID, target_status: OutboundSendStatus
) -> uuid.UUID:
    """H3-6-E — drives a fresh `QUEUED` row to `target_status` via the
    repository's own atomic transitions, same approach as the H3-5-B/H3-6-B
    equivalent fixture helpers in this file's own history."""
    async with database.session_scope() as session:
        repo = WhatsAppOutboundSendRepository(session)
        send = await repo.create(
            conversation_id=conversation_id,
            user_id=user_id,
            idempotency_key=str(uuid.uuid4()),
            text_body="status check",
        )
        if target_status == OutboundSendStatus.QUEUED:
            return send.id
        claimed = await repo.claim(send.id)
        if target_status == OutboundSendStatus.SENDING:
            return claimed.id
        if target_status == OutboundSendStatus.SENT:
            sent = await repo.mark_sent(claimed.id, wa_message_id=f"wamid.{uuid.uuid4().hex[:12]}")
            return sent.id
        if target_status == OutboundSendStatus.FAILED:
            failed = await repo.mark_failed(
                claimed.id,
                category=SendFailureCategory.NOT_SENT,
                error="x",
                next_retry_at=datetime.now(timezone.utc) + timedelta(seconds=60),
            )
            return failed.id
        unknown = await repo.mark_unknown(claimed.id, reason="ReadTimeout: x (ambiguous — see H3 design doc): boom")
        return unknown.id


def _seed_outbound_send(
    *,
    conversation_id: uuid.UUID,
    user_id: uuid.UUID,
    target_status: OutboundSendStatus = OutboundSendStatus.QUEUED,
) -> uuid.UUID:
    async def _run():
        result = await _create_outbound_send_with_status(
            conversation_id=conversation_id, user_id=user_id, target_status=target_status
        )
        await database.dispose()
        return result

    return asyncio.run(_run())


def test_list_conversations_requires_authentication():
    with TestClient(app) as client:
        response = client.get("/api/v1/whatsapp/conversations")
    assert response.status_code == 401


def test_list_messages_requires_authentication():
    with TestClient(app) as client:
        response = client.get(f"/api/v1/whatsapp/conversations/{uuid.uuid4()}/messages")
    assert response.status_code == 401


def test_send_message_requires_authentication():
    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/whatsapp/conversations/{uuid.uuid4()}/messages", json={"text": "hi", "idempotency_key": "k"}
        )
    assert response.status_code == 401


def test_list_conversations_returns_only_the_caller_s_own():
    user_id, conversation_id = _seed()

    with TestClient(app) as client:
        response = client.get("/api/v1/whatsapp/conversations", headers=_auth_header(user_id))

    assert response.status_code == 200
    body = response.json()
    ids = [c["id"] for c in body["data"]]
    assert str(conversation_id) in ids
    # never expose an access_token field on any conversation object
    assert all("access_token" not in c for c in body["data"])


def test_list_conversations_does_not_return_another_users_conversations():
    _, other_conversation_id = _seed()

    with TestClient(app) as client:
        response = client.get("/api/v1/whatsapp/conversations", headers=_auth_header(uuid.uuid4()))

    assert response.status_code == 200
    ids = [c["id"] for c in response.json()["data"]]
    assert str(other_conversation_id) not in ids


def test_list_conversations_pagination_metadata():
    user_id, _ = _seed()

    with TestClient(app) as client:
        response = client.get(
            "/api/v1/whatsapp/conversations", params={"page": 1, "page_size": 1}, headers=_auth_header(user_id)
        )

    assert response.status_code == 200
    metadata = response.json()["metadata"]
    assert metadata["page"] == 1
    assert metadata["page_size"] == 1
    assert len(response.json()["data"]) <= 1
    assert metadata["total"] >= 1


def test_list_messages_for_own_conversation():
    user_id, conversation_id = _seed(message_count=3)

    with TestClient(app) as client:
        response = client.get(
            f"/api/v1/whatsapp/conversations/{conversation_id}/messages",
            params={"page": 1, "page_size": 2},
            headers=_auth_header(user_id),
        )

    assert response.status_code == 200
    body = response.json()
    assert len(body["data"]) == 2
    assert body["metadata"]["total"] == 3


def test_list_messages_returns_404_for_another_users_conversation():
    _, conversation_id = _seed()

    with TestClient(app) as client:
        response = client.get(
            f"/api/v1/whatsapp/conversations/{conversation_id}/messages", headers=_auth_header(uuid.uuid4())
        )

    assert response.status_code == 404


def test_list_messages_returns_404_for_nonexistent_conversation():
    with TestClient(app) as client:
        response = client.get(
            f"/api/v1/whatsapp/conversations/{uuid.uuid4()}/messages", headers=_auth_header()
        )
    assert response.status_code == 404


def test_send_message_queues_and_returns_the_durable_outbound_send():
    """H3-5-B: the endpoint now durably queues instead of sending
    synchronously — the returned `id` is `whatsapp_outbound_sends.id`, not a
    `conversation_messages.id`, and `status` is `QUEUED`, never `SENT`
    (nothing has called Meta yet)."""
    user_id, conversation_id = _seed()

    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/whatsapp/conversations/{conversation_id}/messages",
            json={"text": "On our way!", "idempotency_key": str(uuid.uuid4())},
            headers=_auth_header(user_id),
        )

    assert response.status_code == 201
    data = response.json()["data"]
    assert data["conversation_id"] == str(conversation_id)
    assert data["text_body"] == "On our way!"
    assert data["status"] == "QUEUED"
    assert "access_token" not in data
    assert "direction" not in data  # not a ConversationMessageResponse

    # The row is genuinely durable — a second, independent connection sees it.
    async def _fetch():
        async with database.session_scope() as session:
            return await WhatsAppOutboundSendRepository(session).get_by_id(uuid.UUID(data["id"]))

    row = asyncio.run(_fetch())
    asyncio.run(database.dispose())
    assert row is not None
    assert row.status == OutboundSendStatus.QUEUED
    assert row.text_body == "On our way!"


def test_send_message_never_calls_meta_or_send_reply(monkeypatch):
    """Meta isolation, explicit: the fake Cloud API client must see zero
    calls, and `ConversationService.send_reply` must never be invoked by
    this route."""
    user_id, conversation_id = _seed()

    from app.services.conversation_service import ConversationService as _CS

    send_reply_called = False
    real_send_reply = _CS.send_reply

    async def _tracking_send_reply(self, *args, **kwargs):
        nonlocal send_reply_called
        send_reply_called = True
        return await real_send_reply(self, *args, **kwargs)

    monkeypatch.setattr(_CS, "send_reply", _tracking_send_reply)

    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/whatsapp/conversations/{conversation_id}/messages",
            json={"text": "hi", "idempotency_key": str(uuid.uuid4())},
            headers=_auth_header(user_id),
        )

    assert response.status_code == 201
    assert send_reply_called is False


def test_send_message_requires_no_whatsapp_client_to_succeed(_override_conversation_service):
    """`whatsapp_client` (the fake here) must never be touched — proves the
    request path never needed a Cloud API client at all."""
    fake_client = _override_conversation_service
    user_id, conversation_id = _seed()

    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/whatsapp/conversations/{conversation_id}/messages",
            json={"text": "hi", "idempotency_key": str(uuid.uuid4())},
            headers=_auth_header(user_id),
        )

    assert response.status_code == 201
    assert fake_client.send_text_message_calls == []


def test_send_message_rejects_another_users_conversation():
    _, conversation_id = _seed()

    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/whatsapp/conversations/{conversation_id}/messages",
            json={"text": "hi", "idempotency_key": str(uuid.uuid4())},
            headers=_auth_header(uuid.uuid4()),
        )

    assert response.status_code == 404


def test_send_message_returns_404_for_a_nonexistent_conversation():
    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/whatsapp/conversations/{uuid.uuid4()}/messages",
            json={"text": "hi", "idempotency_key": str(uuid.uuid4())},
            headers=_auth_header(),
        )

    assert response.status_code == 404


def test_send_message_rejects_invalid_body():
    user_id, conversation_id = _seed()

    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/whatsapp/conversations/{conversation_id}/messages",
            json={"text": ""},  # missing idempotency_key, empty text
            headers=_auth_header(user_id),
        )

    assert response.status_code == 422


def test_send_message_retry_with_same_key_and_payload_returns_the_existing_send():
    user_id, conversation_id = _seed()
    idempotency_key = str(uuid.uuid4())

    with TestClient(app) as client:
        first = client.post(
            f"/api/v1/whatsapp/conversations/{conversation_id}/messages",
            json={"text": "hi", "idempotency_key": idempotency_key},
            headers=_auth_header(user_id),
        )
        second = client.post(
            f"/api/v1/whatsapp/conversations/{conversation_id}/messages",
            json={"text": "hi", "idempotency_key": idempotency_key},
            headers=_auth_header(user_id),
        )

    assert first.status_code == 201
    assert second.status_code == 201  # same fixed status code either way, not just for a fresh create
    assert first.json()["data"]["id"] == second.json()["data"]["id"]


def test_send_message_retry_with_same_key_different_text_returns_409():
    user_id, conversation_id = _seed()
    idempotency_key = str(uuid.uuid4())

    with TestClient(app) as client:
        client.post(
            f"/api/v1/whatsapp/conversations/{conversation_id}/messages",
            json={"text": "hi", "idempotency_key": idempotency_key},
            headers=_auth_header(user_id),
        )
        conflict = client.post(
            f"/api/v1/whatsapp/conversations/{conversation_id}/messages",
            json={"text": "a completely different message", "idempotency_key": idempotency_key},
            headers=_auth_header(user_id),
        )

    assert conflict.status_code == 409


@pytest.mark.parametrize(
    "target_status",
    [
        OutboundSendStatus.QUEUED,
        OutboundSendStatus.SENDING,
        OutboundSendStatus.SENT,
        OutboundSendStatus.FAILED,
        OutboundSendStatus.UNKNOWN,
    ],
)
def test_send_message_retry_returns_the_existing_send_regardless_of_its_current_status(target_status):
    """Items 13-17: a same-key, same-payload retry must return the existing
    row exactly as-is — never restarted, requeued, or mutated — no matter
    which of the five states it's currently sitting in."""
    user_id, conversation_id = _seed()
    idempotency_key = str(uuid.uuid4())

    async def _prepare() -> uuid.UUID:
        async with database.session_scope() as session:
            repo = WhatsAppOutboundSendRepository(session)
            send = await repo.create(
                conversation_id=conversation_id,
                user_id=user_id,
                idempotency_key=idempotency_key,
                text_body="hi",
            )
            outbound_send_id = send.id
            if target_status != OutboundSendStatus.QUEUED:
                await repo.claim(outbound_send_id)
            if target_status == OutboundSendStatus.SENT:
                await repo.mark_sent(outbound_send_id, wa_message_id=f"wamid-existing-{uuid.uuid4().hex[:8]}")
            elif target_status == OutboundSendStatus.FAILED:
                await repo.mark_failed(
                    outbound_send_id,
                    category=SendFailureCategory.CONFIRMED_REJECTED_TERMINAL,
                    error="rejected",
                )
            elif target_status == OutboundSendStatus.UNKNOWN:
                await repo.mark_unknown(outbound_send_id, reason="worker crashed")
            return outbound_send_id

    outbound_send_id = asyncio.run(_prepare())
    asyncio.run(database.dispose())

    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/whatsapp/conversations/{conversation_id}/messages",
            json={"text": "hi", "idempotency_key": idempotency_key},
            headers=_auth_header(user_id),
        )

    assert response.status_code == 201
    data = response.json()["data"]
    assert data["id"] == str(outbound_send_id)
    assert data["status"] == target_status.value

    async def _refetch():
        async with database.session_scope() as session:
            return await WhatsAppOutboundSendRepository(session).get_by_id(outbound_send_id)

    row = asyncio.run(_refetch())
    asyncio.run(database.dispose())
    assert row.status == target_status  # never mutated by the retry


def test_send_message_retry_with_same_key_different_conversation_returns_409():
    user_id, conversation_id = _seed()
    _, other_conversation_id = _seed(user_id=user_id)
    idempotency_key = str(uuid.uuid4())

    with TestClient(app) as client:
        client.post(
            f"/api/v1/whatsapp/conversations/{conversation_id}/messages",
            json={"text": "hi", "idempotency_key": idempotency_key},
            headers=_auth_header(user_id),
        )
        conflict = client.post(
            f"/api/v1/whatsapp/conversations/{other_conversation_id}/messages",
            json={"text": "hi", "idempotency_key": idempotency_key},
            headers=_auth_header(user_id),
        )

    assert conflict.status_code == 409


def test_mark_conversation_read_requires_authentication():
    with TestClient(app) as client:
        response = client.post(f"/api/v1/whatsapp/conversations/{uuid.uuid4()}/read")
    assert response.status_code == 401


def test_mark_conversation_read_returns_zero_unread_count():
    user_id, conversation_id = _seed(message_count=3)

    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/whatsapp/conversations/{conversation_id}/read", headers=_auth_header(user_id)
        )

    assert response.status_code == 200
    assert response.json()["data"]["unread_count"] == 0


def test_mark_conversation_read_rejects_another_users_conversation():
    _, conversation_id = _seed()

    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/whatsapp/conversations/{conversation_id}/read", headers=_auth_header(uuid.uuid4())
        )

    assert response.status_code == 404


def test_list_conversations_includes_unread_count_and_last_read_at():
    """WA-1 (H8): a client must be able to reconstruct unread state from
    this response alone, without ever having had the realtime WebSocket
    open."""
    user_id, conversation_id = _seed(message_count=3)

    with TestClient(app) as client:
        response = client.get("/api/v1/whatsapp/conversations", headers=_auth_header(user_id))

    assert response.status_code == 200
    item = next(c for c in response.json()["data"] if c["id"] == str(conversation_id))
    assert item["unread_count"] == 3
    assert item["last_read_at"] is None


def test_list_conversations_unread_count_reflects_mark_read():
    user_id, conversation_id = _seed(message_count=2)

    with TestClient(app) as client:
        client.post(f"/api/v1/whatsapp/conversations/{conversation_id}/read", headers=_auth_header(user_id))
        response = client.get("/api/v1/whatsapp/conversations", headers=_auth_header(user_id))

    item = next(c for c in response.json()["data"] if c["id"] == str(conversation_id))
    assert item["unread_count"] == 0
    assert item["last_read_at"] is not None


def test_conversation_response_never_exposes_whatsapp_account_credentials():
    """Explicit end-to-end proof: not even a nested/expanded object leaks
    `access_token` anywhere in the response body."""
    user_id, conversation_id = _seed()

    with TestClient(app) as client:
        conversations_response = client.get("/api/v1/whatsapp/conversations", headers=_auth_header(user_id))
        messages_response = client.get(
            f"/api/v1/whatsapp/conversations/{conversation_id}/messages", headers=_auth_header(user_id)
        )

    assert "access_token" not in conversations_response.text
    assert _LEAKY_TOKEN not in conversations_response.text
    assert "access_token" not in messages_response.text
    assert _LEAKY_TOKEN not in messages_response.text


# ----------------------------------------------------------------------
# GET /whatsapp/conversations/{conversation_id}/outbound/{outbound_send_id}
# (H3-6-E) — customer-facing, read-only outbound-send status
# ----------------------------------------------------------------------


def _status_url(conversation_id: uuid.UUID, outbound_send_id: uuid.UUID) -> str:
    return f"/api/v1/whatsapp/conversations/{conversation_id}/outbound/{outbound_send_id}"


def test_get_outbound_send_status_requires_authentication():
    user_id, conversation_id = _seed()
    outbound_send_id = _seed_outbound_send(conversation_id=conversation_id, user_id=user_id)

    with TestClient(app) as client:
        response = client.get(_status_url(conversation_id, outbound_send_id))

    assert response.status_code == 401


def test_get_outbound_send_status_authenticated_owner_can_inspect_own_send():
    user_id, conversation_id = _seed()
    outbound_send_id = _seed_outbound_send(conversation_id=conversation_id, user_id=user_id)

    with TestClient(app) as client:
        response = client.get(_status_url(conversation_id, outbound_send_id), headers=_auth_header(user_id))

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["id"] == str(outbound_send_id)
    assert data["conversation_id"] == str(conversation_id)
    assert data["status"] == "QUEUED"


def test_get_outbound_send_status_rejects_another_users_send():
    user_id, conversation_id = _seed()
    outbound_send_id = _seed_outbound_send(conversation_id=conversation_id, user_id=user_id)

    with TestClient(app) as client:
        response = client.get(_status_url(conversation_id, outbound_send_id), headers=_auth_header(uuid.uuid4()))

    assert response.status_code == 404


def test_get_outbound_send_status_rejects_a_send_from_a_different_conversation_of_the_same_user():
    """Item 4: a user cannot retrieve an outbound send belonging to a
    DIFFERENT conversation they own by swapping the URL's conversation id —
    both ownership predicates (`user_id` AND `conversation_id`) are
    enforced together, not `user_id` alone."""
    user_id, conversation_id = _seed()
    _, other_conversation_id = _seed(user_id=user_id)
    outbound_send_id = _seed_outbound_send(conversation_id=conversation_id, user_id=user_id)

    with TestClient(app) as client:
        response = client.get(_status_url(other_conversation_id, outbound_send_id), headers=_auth_header(user_id))

    assert response.status_code == 404


def test_get_outbound_send_status_404_and_not_authenticated_404_look_identical():
    """Item 5: a nonexistent id, another user's id, and a wrong-conversation
    id must all produce the SAME 404 response shape — no enumeration signal."""
    user_id, conversation_id = _seed()
    outbound_send_id = _seed_outbound_send(conversation_id=conversation_id, user_id=user_id)

    with TestClient(app) as client:
        missing = client.get(_status_url(conversation_id, uuid.uuid4()), headers=_auth_header(user_id))
        wrong_user = client.get(_status_url(conversation_id, outbound_send_id), headers=_auth_header(uuid.uuid4()))

    assert missing.status_code == wrong_user.status_code == 404
    assert missing.json()["success"] == wrong_user.json()["success"] == False  # noqa: E712 - explicit envelope check


@pytest.mark.parametrize(
    "target_status",
    [
        OutboundSendStatus.QUEUED,
        OutboundSendStatus.SENDING,
        OutboundSendStatus.SENT,
        OutboundSendStatus.FAILED,
        OutboundSendStatus.UNKNOWN,
    ],
)
def test_get_outbound_send_status_represents_every_state_faithfully(target_status):
    """Items 6-10: all five states round-trip through the endpoint exactly
    as persisted — never mapped onto a different status."""
    user_id, conversation_id = _seed()
    outbound_send_id = _seed_outbound_send(
        conversation_id=conversation_id, user_id=user_id, target_status=target_status
    )

    with TestClient(app) as client:
        response = client.get(_status_url(conversation_id, outbound_send_id), headers=_auth_header(user_id))

    assert response.status_code == 200
    assert response.json()["data"]["status"] == target_status.value


def test_get_outbound_send_status_exposes_wa_message_id_and_conversation_message_id_when_present():
    """Items 11-12."""
    user_id, conversation_id = _seed()
    outbound_send_id = _seed_outbound_send(
        conversation_id=conversation_id, user_id=user_id, target_status=OutboundSendStatus.SENT
    )

    with TestClient(app) as client:
        response = client.get(_status_url(conversation_id, outbound_send_id), headers=_auth_header(user_id))

    data = response.json()["data"]
    assert data["wa_message_id"] is not None
    # H3-4 reconstruction hasn't run in this test (no worker involved) —
    # faithfully reflects the persisted state, not forced/invented.
    assert data["conversation_message_id"] is None


def test_get_outbound_send_status_exposes_next_retry_at_and_last_error_and_attempt_count():
    """Items 13-15."""
    user_id, conversation_id = _seed()
    outbound_send_id = _seed_outbound_send(
        conversation_id=conversation_id, user_id=user_id, target_status=OutboundSendStatus.FAILED
    )

    with TestClient(app) as client:
        response = client.get(_status_url(conversation_id, outbound_send_id), headers=_auth_header(user_id))

    data = response.json()["data"]
    assert data["next_retry_at"] is not None
    assert data["last_error"] is not None
    assert "NOT_SENT" in data["last_error"]
    assert data["attempt_count"] == 1


def test_get_outbound_send_status_never_exposes_account_credentials():
    user_id, conversation_id = _seed()
    outbound_send_id = _seed_outbound_send(conversation_id=conversation_id, user_id=user_id)

    with TestClient(app) as client:
        response = client.get(_status_url(conversation_id, outbound_send_id), headers=_auth_header(user_id))

    assert "access_token" not in response.text
    assert _LEAKY_TOKEN not in response.text


def test_get_outbound_send_status_is_read_only():
    """Items 16-19: a GET must never mutate status, attempt_count,
    next_retry_at, or last_error."""
    user_id, conversation_id = _seed()
    outbound_send_id = _seed_outbound_send(
        conversation_id=conversation_id, user_id=user_id, target_status=OutboundSendStatus.FAILED
    )

    with TestClient(app) as client:
        before = client.get(_status_url(conversation_id, outbound_send_id), headers=_auth_header(user_id)).json()[
            "data"
        ]
        client.get(_status_url(conversation_id, outbound_send_id), headers=_auth_header(user_id))  # second read
        after = client.get(_status_url(conversation_id, outbound_send_id), headers=_auth_header(user_id)).json()[
            "data"
        ]

    assert after["status"] == before["status"]
    assert after["attempt_count"] == before["attempt_count"]
    assert after["next_retry_at"] == before["next_retry_at"]
    assert after["last_error"] == before["last_error"]


def test_get_outbound_send_status_does_not_trigger_meta_or_reconstruction(_override_conversation_service):
    """Items 20-21: a GET must never call Meta (the fake client sees zero
    calls) and never triggers H3-4 reconstruction (a SENT row with no
    `conversation_message_id` stays exactly that way after the GET)."""
    fake_client = _override_conversation_service
    user_id, conversation_id = _seed()
    outbound_send_id = _seed_outbound_send(
        conversation_id=conversation_id, user_id=user_id, target_status=OutboundSendStatus.SENT
    )

    with TestClient(app) as client:
        response = client.get(_status_url(conversation_id, outbound_send_id), headers=_auth_header(user_id))

    assert response.status_code == 200
    assert fake_client.send_text_message_calls == []
    assert response.json()["data"]["conversation_message_id"] is None  # reconstruction never ran


def test_a_customer_without_a_phone_number_is_listed_and_cant_be_replied_to_yet():
    """WA5-1a: one such customer must not break the whole inbox."""
    user_id, _ = _seed()

    async def add() -> uuid.UUID:
        async with database.session_scope() as session:
            [account] = await WhatsAppAccountRepository(session).list_for_user(user_id)
            conversation = await ConversationRepository(session).get_or_create(
                user_id=user_id, whatsapp_account_id=account.id, contact_wa_id=None, contact_name=None,
                contact_user_id=f"US.{uuid.uuid4().int}",
            )
        await database.dispose()
        return conversation.id

    conversation_id = asyncio.run(add())
    with TestClient(app) as client:
        listing = client.get("/api/v1/whatsapp/conversations", headers=_auth_header(user_id))
        reply = client.post(
            f"/api/v1/whatsapp/conversations/{conversation_id}/messages",
            headers=_auth_header(user_id), json={"text": "hi", "idempotency_key": "k"},
        )
    assert listing.status_code == 200
    numbers = {item["id"]: item["contact_wa_id"] for item in listing.json()["data"]}
    assert len(numbers) == 2 and numbers[str(conversation_id)] is None
    assert reply.status_code == 409 and "phone number" in reply.text

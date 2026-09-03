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
from datetime import datetime, timezone

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_conversation_service
from app.core.config import get_settings
from app.db.session import database, get_db
from app.main import app
from app.models.enums import MessageDirection
from app.repositories.conversation_message_repository import ConversationMessageRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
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
        )

    app.dependency_overrides[get_conversation_service] = override
    yield fake_client
    app.dependency_overrides.pop(get_conversation_service, None)


async def _seed_conversation_with_messages(*, message_count: int = 1) -> tuple[uuid.UUID, uuid.UUID]:
    """Returns (user_id, conversation_id). Real, committed rows (this file
    hits the live DB, not a rollback fixture) — unique ids per call keep
    concurrent test runs from colliding."""
    async with database.session_scope() as session:
        account = await WhatsAppAccountRepository(session).upsert_by_phone_number_id(
            user_id=uuid.uuid4(),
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


def _seed(*, message_count: int = 1) -> tuple[uuid.UUID, uuid.UUID]:
    """Runs `_seed_conversation_with_messages` in its own event loop (via
    `asyncio.run`), then disposes the shared `database` engine before that
    loop closes — otherwise a connection opened on this loop sits in the
    pool and gets checked out again by `TestClient`'s own (different) loop
    right after, which asyncpg rejects outright. Same "dispose after a
    loop-bound use" pattern `test_outbox_worker.py`'s fixture already
    documents for the identical reason.
    """

    async def _run():
        result = await _seed_conversation_with_messages(message_count=message_count)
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


def test_send_message_persists_and_returns_outbound_message():
    user_id, conversation_id = _seed()

    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/whatsapp/conversations/{conversation_id}/messages",
            json={"text": "On our way!", "idempotency_key": str(uuid.uuid4())},
            headers=_auth_header(user_id),
        )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["direction"] == "OUTBOUND"
    assert data["text_body"] == "On our way!"
    assert data["status"] == "SENT"
    assert "access_token" not in data


def test_send_message_rejects_another_users_conversation():
    _, conversation_id = _seed()

    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/whatsapp/conversations/{conversation_id}/messages",
            json={"text": "hi", "idempotency_key": str(uuid.uuid4())},
            headers=_auth_header(uuid.uuid4()),
        )

    assert response.status_code == 404


def test_send_message_retry_with_same_idempotency_key_returns_same_message():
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

    assert first.json()["data"]["id"] == second.json()["data"]["id"]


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

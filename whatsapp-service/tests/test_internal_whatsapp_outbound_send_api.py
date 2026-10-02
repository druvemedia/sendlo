"""API-layer tests for H3-6-D's admin-scoped, read-only investigation
endpoint: `GET /api/v1/internal/whatsapp-outbound-sends/{outbound_send_id}`.

Run against the real app (real Postgres) with the FastAPI lifespan
triggered — same "real, non-rolled-back DB" posture as
`test_conversations_api.py`, whose `_seed()`-then-`TestClient` pattern this
file reuses exactly (a connection opened on `_seed()`'s own event loop must
never be reused on `TestClient`'s different one — see that file's own
module docstring for why `database.dispose()` is called between them).

No `ConversationService` override is needed here (unlike
`test_conversations_api.py`): this endpoint's own code path
(`ConversationService.get_unknown_outbound_send_for_investigation`) never
touches `whatsapp_client`/`redis_client` at all, so the real, un-overridden
`get_conversation_service` dependency is exactly what a real deployment
would use too.
"""

import asyncio
import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.enums import OutboundSendStatus, SendFailureCategory
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.repositories.whatsapp_outbound_send_repository import (
    STALE_SENDING_RECOVERY_REASON,
    WhatsAppOutboundSendRepository,
)


def _admin_headers() -> dict[str, str]:
    settings = get_settings()
    return {
        "Authorization": f"Bearer {settings.admin_service_credential}",
        "X-Admin-Service-Identity": "admin-service",
        "X-Admin-User-Id": "admin-user-1",
    }


async def _seed_outbound_send(
    *, user_id: uuid.UUID | None = None, target_status: OutboundSendStatus = OutboundSendStatus.UNKNOWN, reason: str = "ReadTimeout: x (ambiguous — see H3 design doc): boom"
) -> tuple[uuid.UUID, uuid.UUID]:
    """Returns (user_id, outbound_send_id). Real, committed rows — unique
    ids per call, same "no explicit cleanup, rely on uniqueness" convention
    already used throughout this service's own API test files."""
    async with database.session_scope() as session:
        account = await WhatsAppAccountRepository(session).upsert_by_phone_number_id(
            user_id=user_id or uuid.uuid4(),
            waba_id=f"waba-{uuid.uuid4().hex[:8]}",
            phone_number_id=f"phone-{uuid.uuid4().hex[:8]}",
            access_token="fake-token",
            display_phone_number=None,
            verified_name=None,
        )
        conversation = await ConversationRepository(session).get_or_create(
            user_id=account.user_id,
            whatsapp_account_id=account.id,
            contact_wa_id=f"1555{uuid.uuid4().hex[:7]}",
            contact_name=None,
        )
        repo = WhatsAppOutboundSendRepository(session)
        send = await repo.create(
            conversation_id=conversation.id,
            user_id=account.user_id,
            idempotency_key=str(uuid.uuid4()),
            text_body="hi",
        )
        if target_status == OutboundSendStatus.QUEUED:
            return account.user_id, send.id
        claimed = await repo.claim(send.id)
        if target_status == OutboundSendStatus.SENDING:
            return account.user_id, claimed.id
        if target_status == OutboundSendStatus.SENT:
            sent = await repo.mark_sent(claimed.id, wa_message_id=f"wamid.{uuid.uuid4().hex[:12]}")
            return account.user_id, sent.id
        if target_status == OutboundSendStatus.FAILED:
            failed = await repo.mark_failed(claimed.id, category=SendFailureCategory.NOT_SENT, error="x")
            return account.user_id, failed.id
        unknown = await repo.mark_unknown(claimed.id, reason=reason)
        return account.user_id, unknown.id


def _seed(
    *, user_id: uuid.UUID | None = None, target_status: OutboundSendStatus = OutboundSendStatus.UNKNOWN, reason: str = "ReadTimeout: x (ambiguous — see H3 design doc): boom"
) -> tuple[uuid.UUID, uuid.UUID]:
    async def _run():
        result = await _seed_outbound_send(user_id=user_id, target_status=target_status, reason=reason)
        await database.dispose()
        return result

    return asyncio.run(_run())


def test_get_unknown_outbound_send_requires_a_service_credential():
    _, send_id = _seed()

    with TestClient(app) as client:
        response = client.get(f"/api/v1/internal/whatsapp-outbound-sends/{send_id}")

    assert response.status_code == 401


def test_get_unknown_outbound_send_rejects_a_wrong_credential():
    _, send_id = _seed()

    with TestClient(app) as client:
        response = client.get(
            f"/api/v1/internal/whatsapp-outbound-sends/{send_id}",
            headers={
                "Authorization": "Bearer wrong-credential",
                "X-Admin-Service-Identity": "admin-service",
                "X-Admin-User-Id": "admin-user-1",
            },
        )

    assert response.status_code == 401


def test_get_unknown_outbound_send_returns_the_expected_investigation_fields():
    user_id, send_id = _seed(reason="ReadTimeout: x (ambiguous — see H3 design doc): boom")

    with TestClient(app) as client:
        response = client.get(f"/api/v1/internal/whatsapp-outbound-sends/{send_id}", headers=_admin_headers())

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["id"] == str(send_id)
    assert data["user_id"] == str(user_id)
    assert data["status"] == "UNKNOWN"
    assert data["text_body"] == "hi"
    assert data["attempt_count"] == 1
    assert data["next_retry_at"] is None
    assert data["last_error"] == "ReadTimeout: x (ambiguous — see H3 design doc): boom"
    assert data["unknown_reason"] == "READ_TIMEOUT"
    assert data["wa_message_id"] is None
    assert data["conversation_message_id"] is None
    assert data["has_reconstructed_message"] is False
    assert "conversation_id" in data
    assert "idempotency_key" in data
    assert "claimed_at" in data
    assert "created_at" in data
    assert "updated_at" in data
    # never leaks account credentials
    assert "access_token" not in data


@pytest.mark.parametrize(
    "target_status", [OutboundSendStatus.QUEUED, OutboundSendStatus.SENDING, OutboundSendStatus.SENT, OutboundSendStatus.FAILED]
)
def test_get_unknown_outbound_send_404s_for_a_non_unknown_row(target_status):
    _, send_id = _seed(target_status=target_status)

    with TestClient(app) as client:
        response = client.get(f"/api/v1/internal/whatsapp-outbound-sends/{send_id}", headers=_admin_headers())

    assert response.status_code == 404


def test_get_unknown_outbound_send_404s_for_a_missing_id():
    with TestClient(app) as client:
        response = client.get(
            f"/api/v1/internal/whatsapp-outbound-sends/{uuid.uuid4()}", headers=_admin_headers()
        )

    assert response.status_code == 404


def test_admin_can_inspect_any_users_unknown_send_no_ownership_check():
    """This tooling is admin-scoped, not user-scoped — there is no
    `user_id` filter to bypass, and a valid admin credential can retrieve
    ANY user's UNKNOWN send, by design (same trust boundary as the
    existing purge endpoint)."""
    user_a, send_a = _seed()
    user_b, send_b = _seed()

    with TestClient(app) as client:
        response_a = client.get(f"/api/v1/internal/whatsapp-outbound-sends/{send_a}", headers=_admin_headers())
        response_b = client.get(f"/api/v1/internal/whatsapp-outbound-sends/{send_b}", headers=_admin_headers())

    assert response_a.status_code == 200
    assert response_a.json()["data"]["user_id"] == str(user_a)
    assert response_b.status_code == 200
    assert response_b.json()["data"]["user_id"] == str(user_b)


def test_investigation_lookup_does_not_mutate_the_row():
    _, send_id = _seed()

    with TestClient(app) as client:
        before = client.get(f"/api/v1/internal/whatsapp-outbound-sends/{send_id}", headers=_admin_headers()).json()[
            "data"
        ]
        client.get(f"/api/v1/internal/whatsapp-outbound-sends/{send_id}", headers=_admin_headers())  # second read
        after = client.get(f"/api/v1/internal/whatsapp-outbound-sends/{send_id}", headers=_admin_headers()).json()[
            "data"
        ]

    assert after["status"] == before["status"] == "UNKNOWN"
    assert after["attempt_count"] == before["attempt_count"]
    assert after["next_retry_at"] == before["next_retry_at"]
    assert after["last_error"] == before["last_error"]
    assert after["updated_at"] == before["updated_at"]


@pytest.mark.parametrize(
    "reason,expected_category",
    [
        (STALE_SENDING_RECOVERY_REASON, "STALE_SENDING_RECOVERY"),
        ("WriteTimeout: x (ambiguous — see H3 design doc): boom", "WRITE_TIMEOUT"),
        ("HTTP 500 (ambiguous — see H3 design doc): boom", "HTTP_5XX"),
        ("2xx response without a valid wamid", "ACCEPTED_WITHOUT_WAMID"),
    ],
)
def test_every_unknown_flavor_can_be_inspected(reason, expected_category):
    """Items 15-18: every real code path that produces UNKNOWN — stale-
    SENDING recovery, WriteTimeout, 5xx, and 2xx-without-wamid — is
    inspectable, with the correct derived `unknown_reason`."""
    _, send_id = _seed(reason=reason)

    with TestClient(app) as client:
        response = client.get(f"/api/v1/internal/whatsapp-outbound-sends/{send_id}", headers=_admin_headers())

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["status"] == "UNKNOWN"
    assert data["last_error"] == reason
    assert data["unknown_reason"] == expected_category


def test_no_mutation_route_exists_for_outbound_send_investigation():
    """Item 19: this router must expose GET only — no retry/requeue/resend/
    status-mutation/delete operation anywhere on this path."""
    from app.api.v1.internal_whatsapp_outbound_send import router

    for route in router.routes:
        assert route.methods == {"GET"}, f"unexpected non-GET method(s) on {route.path}: {route.methods}"

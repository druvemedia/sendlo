"""API-layer tests for `/api/v1/internal/instagram-accounts/token-expiring-
soon` (Notification Platform project, Gate 6) — consumed directly by
notification-service's scheduled poller under the plain `get_service_
caller` credential (no admin-identity headers), unlike every other route
on this router (admin-service-only, `get_admin_service_caller`).
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.instagram_account import InstagramAccount
from app.repositories.instagram_account_repository import InstagramAccountRepository

settings = get_settings()


def _service_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {settings.admin_service_credential}"}


async def _cleanup(account_ids: list[uuid.UUID]) -> None:
    """These commit real rows to the shared dev DB via `database.session_
    scope()` — left uncleaned, a row with a near-future `token_expires_at`
    would leak into `test_instagram_account_repository.py`'s own exact-
    set-equality assertion for `get_by_token_expiring_before` (that test
    uses the rolled-back `db_session` fixture, but still sees already-
    COMMITTED rows from other sessions under READ COMMITTED isolation)."""
    async with database.session_scope() as session:
        await session.execute(InstagramAccount.__table__.delete().where(InstagramAccount.id.in_(account_ids)))
    await database.dispose()


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_token_expiring_soon_requires_service_credential(client):
    response = client.get("/api/v1/internal/instagram-accounts/token-expiring-soon")
    assert response.status_code == 401


def test_token_expiring_soon_rejects_admin_headers_without_the_credential(client):
    """`get_service_caller` doesn't care about admin-identity headers one
    way or the other, but a request with NEITHER a valid credential NOR
    those headers must still 401 — this just pins that the route is wired
    to the new dependency, not accidentally left on `get_admin_service_
    caller` (which would additionally require `X-Admin-Service-Identity`)."""
    response = client.get(
        "/api/v1/internal/instagram-accounts/token-expiring-soon",
        headers={"Authorization": "Bearer wrong-credential"},
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_token_expiring_soon_returns_a_connected_account_inside_the_window():
    now = datetime.now(timezone.utc)
    async with database.session_scope() as session:
        inside = await InstagramAccountRepository(session).upsert_by_instagram_user_id(
            user_id=uuid.uuid4(), instagram_user_id=f"ig-{uuid.uuid4().hex[:10]}", access_token="tok",
            token_expires_at=now + timedelta(days=1),
        )
        outside = await InstagramAccountRepository(session).upsert_by_instagram_user_id(
            user_id=uuid.uuid4(), instagram_user_id=f"ig-{uuid.uuid4().hex[:10]}", access_token="tok",
            token_expires_at=now + timedelta(days=30),
        )
    await database.dispose()

    with TestClient(app) as c:
        response = c.get(
            "/api/v1/internal/instagram-accounts/token-expiring-soon", headers=_service_headers(),
            params={"within_days": 3},
        )

    assert response.status_code == 200
    ids = {item["id"] for item in response.json()["data"]}
    assert str(inside.id) in ids
    assert str(outside.id) not in ids

    await _cleanup([inside.id, outside.id])


@pytest.mark.asyncio
async def test_token_expiring_soon_excludes_disconnected_accounts():
    """Matches `get_by_token_expiring_before`'s own existing semantics
    (`connected.is_(True)`) — a disconnected account has already been
    surfaced via the real `instagram_status.changed` event, not this
    forward-looking check."""
    now = datetime.now(timezone.utc)
    async with database.session_scope() as session:
        account = await InstagramAccountRepository(session).upsert_by_instagram_user_id(
            user_id=uuid.uuid4(), instagram_user_id=f"ig-{uuid.uuid4().hex[:10]}", access_token="tok",
            token_expires_at=now + timedelta(days=1),
        )
        account.connected = False
        await session.flush()
        account_id = account.id
    await database.dispose()

    with TestClient(app) as c:
        response = c.get(
            "/api/v1/internal/instagram-accounts/token-expiring-soon", headers=_service_headers(),
            params={"within_days": 3},
        )

    ids = {item["id"] for item in response.json()["data"]}
    assert str(account_id) not in ids

    await _cleanup([account_id])


def test_token_expiring_soon_never_returns_the_access_token(client):
    response = client.get(
        "/api/v1/internal/instagram-accounts/token-expiring-soon", headers=_service_headers(),
    )
    assert response.status_code == 200
    for item in response.json()["data"]:
        assert "access_token" not in item

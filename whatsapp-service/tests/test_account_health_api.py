"""WA-3 routes: account health, recheck and the admin's send limits."""

import asyncio
import uuid

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_account_service
from app.core.config import get_settings
from app.db.session import database, get_db
from app.main import app
from app.models.send_limit_settings import SendLimitSettings
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.services.account_service import WhatsAppAccountService
from sendlo_shared.security import create_access_token
from tests.fake_meta import FakeMeta, managed_settings

LIMITS_URL = "/api/v1/internal/whatsapp/send-limits"
ADMIN = {
    "Authorization": f"Bearer {get_settings().admin_service_credential}",
    "X-Admin-Service-Identity": "admin-service",
    "X-Admin-User-Id": "admin-1",
}
FIELDS = ("per_conversation_per_minute", "per_user_per_minute", "per_number_per_day")


def _user(user_id: uuid.UUID) -> dict[str, str]:
    s = get_settings()
    token = create_access_token(
        subject=str(user_id), secret_key=s.jwt_secret_key, algorithm=s.jwt_algorithm, issuer=s.jwt_issuer,
        audience=s.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


async def _reset_limits() -> None:
    async with database.session_scope() as session:
        await session.execute(delete(SendLimitSettings))
    await database.dispose()


@pytest.fixture
def meta():
    return FakeMeta()


@pytest.fixture
def client(meta):
    asyncio.run(_reset_limits())

    def service(db: AsyncSession = Depends(get_db)) -> WhatsAppAccountService:
        return WhatsAppAccountService(
            accounts_repo=WhatsAppAccountRepository(db), whatsapp_client=meta.client(), settings=managed_settings()
        )

    app.dependency_overrides[get_account_service] = service
    with TestClient(app) as test_client:
        yield test_client
        test_client.portal.call(database.dispose)
    app.dependency_overrides.clear()
    asyncio.run(_reset_limits())


def _connect(client, meta, user_id):
    waba, number, token = (f"wa3api-{uuid.uuid4().hex[:10]}" for _ in range(3))
    meta.add_account(waba, number, token)
    response = client.post(
        "/api/v1/whatsapp/accounts/connect",
        json={"waba_id": waba, "phone_number_id": number, "access_token": token},
        headers=_user(user_id),
    )
    return response, token


def test_health_shows_the_subscription_and_never_the_token(client, meta):
    user_id = uuid.uuid4()
    response, token = _connect(client, meta, user_id)
    assert response.status_code == 200
    connected = response.json()["data"]
    assert (connected["health"], connected["subscription_status"]) == ("HEALTHY", "SUBSCRIBED")

    calls = len(meta.calls)
    url = f"/api/v1/whatsapp/accounts/{connected['id']}/health"
    health = client.get(url, headers=_user(user_id))
    data = health.json()["data"]
    assert (data["health"], data["auth_status"], data["subscription_status"]) == ("HEALTHY", "OK", "SUBSCRIBED")
    assert data["last_inbound_at"] is None and data["checked_at"]
    assert len(meta.calls) == calls  # reading never calls Meta

    recheck = client.post(f"{url}/recheck", headers=_user(user_id))
    assert recheck.json()["data"]["health"] == "HEALTHY"
    assert len(meta.calls) > calls
    listed = client.get("/api/v1/whatsapp/accounts", headers=_user(user_id))
    assert listed.json()["data"][0]["health"] == "HEALTHY"
    assert all(token not in r.text for r in (response, health, recheck, listed))


def test_another_users_account_does_not_exist_for_them(client, meta):
    response, _ = _connect(client, meta, uuid.uuid4())
    url = f"/api/v1/whatsapp/accounts/{response.json()['data']['id']}/health"
    stranger = _user(uuid.uuid4())
    assert client.get(url, headers=stranger).status_code == 404
    assert client.post(f"{url}/recheck", headers=stranger).status_code == 404
    assert client.get(url).status_code == 401


def test_a_refused_connection_names_a_code_the_client_can_act_on(client, meta):
    meta.add_account("wa3api-w", "wa3api-n", "wa3api-t", app_id="999")
    response = client.post(
        "/api/v1/whatsapp/accounts/connect",
        json={"waba_id": "wa3api-w", "phone_number_id": "wa3api-n", "access_token": "wa3api-t"},
        headers=_user(uuid.uuid4()),
    )
    assert response.status_code == 422
    assert "WRONG_APP" in response.text


def test_send_limits_start_at_the_confirmed_defaults_and_need_the_admin_credential(client):
    assert client.get(LIMITS_URL).status_code == 401
    assert client.put(LIMITS_URL, json=dict.fromkeys(FIELDS, 1), headers=_user(uuid.uuid4())).status_code == 401
    data = client.get(LIMITS_URL, headers=ADMIN).json()["data"]
    assert data["effective"] == data["defaults"] == dict(zip(FIELDS, (20, 60, 5000), strict=True))


def test_admin_can_change_reset_and_not_break_the_send_limits(client):
    change = dict(zip(FIELDS, (5, None, 0), strict=True))
    data = client.put(LIMITS_URL, json=change, headers=ADMIN).json()["data"]
    assert data["effective"] == dict(zip(FIELDS, (5, 60, 0), strict=True))
    for invalid in ({**change, FIELDS[0]: -1}, {FIELDS[0]: 5}, {**change, "other": 1}):
        assert client.put(LIMITS_URL, json=invalid, headers=ADMIN).status_code == 422
    assert client.get(LIMITS_URL, headers=ADMIN).json()["data"] == data
    reset = client.put(LIMITS_URL, json=dict.fromkeys(FIELDS), headers=ADMIN).json()["data"]
    assert reset["effective"] == reset["defaults"]

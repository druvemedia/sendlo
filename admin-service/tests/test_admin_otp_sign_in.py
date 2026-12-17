"""Admin sign-in and enrolment by SMS code, through the real app and database.

auth-service's side of the contract is `otp` (`FakeOtpClient`): expiry, attempt
limits, cooldowns and replay are enforced and tested there
(`auth-service/tests/test_internal_otp_api.py`). What is tested here is who
may sign in, and that nobody is told why they may not.
"""

import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.main import app
from app.models.admin_user import UNUSABLE_PASSWORD_HASH
from app.repositories.admin_user_repository import AdminUserRepository
from sendlo_shared.exceptions import ExternalServiceException, RateLimitException
from tests._helpers import auth_header, create_enrolled_admin, create_real_admin, new_phone

AUTH = "/api/v1/admin/auth"


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


@asynccontextmanager
async def _own_session():
    """Not the app's `database`: by now its pool belongs to the event loop of
    `TestClient`."""
    engine = create_async_engine(get_settings().database_url, poolclass=NullPool)
    async with AsyncSession(engine) as session, session.begin():
        yield session


async def _update(admin_id, **fields) -> None:
    async with _own_session() as session:
        row = await AdminUserRepository(session).get_by_id(admin_id)
        for name, value in fields.items():
            setattr(row, name, value)


def _enrollment_token(client, otp, email: str) -> str:
    client.post(f"{AUTH}/enroll/request", json={"email": email})
    response = client.post(f"{AUTH}/enroll/verify", json={"email": email, "code": otp.CODE})
    assert response.status_code == 200, response.text
    return response.json()["data"]["enrollment_token"]


# ---------------------------------------------------------------------------
# Sign-in
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_sign_in_returns_tokens_that_work(client, otp):
    admin = await create_enrolled_admin(roles=["ANALYST"])

    assert client.post(f"{AUTH}/otp/request", json={"phone": admin.phone}).status_code == 200
    response = client.post(f"{AUTH}/otp/verify", json={"phone": admin.phone, "code": otp.CODE})

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["access_token"] != data["refresh_token"]
    assert data["admin"]["phone_enrolled"] is True
    me = client.get(f"{AUTH}/me", headers=auth_header(data["access_token"]))
    assert me.json()["data"]["admin"]["id"] == str(admin.id)


@pytest.mark.asyncio
async def test_a_code_signs_in_once(client, otp):
    admin = await create_enrolled_admin(roles=["ANALYST"])
    client.post(f"{AUTH}/otp/request", json={"phone": admin.phone})
    body = {"phone": admin.phone, "code": otp.CODE}

    assert client.post(f"{AUTH}/otp/verify", json=body).status_code == 200
    assert client.post(f"{AUTH}/otp/verify", json=body).status_code == 401


@pytest.mark.asyncio
async def test_nobody_learns_whether_a_number_belongs_to_an_admin(client, otp):
    enrolled = await create_enrolled_admin(roles=["ANALYST"])
    disabled = await create_enrolled_admin(roles=["ANALYST"])
    await _update(disabled.id, is_active=False)
    phones = [enrolled.phone, disabled.phone, new_phone()]

    requested = [client.post(f"{AUTH}/otp/request", json={"phone": p}) for p in phones]
    rejected = [client.post(f"{AUTH}/otp/verify", json={"phone": p, "code": "000000"}) for p in phones]

    assert otp.delivered == [("admin_phone", enrolled.phone)]
    assert len(otp.requests) == 3  # the others still went through the same call
    for responses, status in ((requested, 200), (rejected, 401)):
        assert {r.status_code for r in responses} == {status}
        assert len({(r.json()["message"], str(r.json().get("errors"))) for r in responses}) == 1


@pytest.mark.asyncio
async def test_admin_disabled_after_the_code_was_sent_cannot_sign_in(client, otp):
    admin = await create_enrolled_admin(roles=["ANALYST"])
    client.post(f"{AUTH}/otp/request", json={"phone": admin.phone})
    await _update(admin.id, is_active=False)

    assert client.post(f"{AUTH}/otp/verify", json={"phone": admin.phone, "code": otp.CODE}).status_code == 401


@pytest.mark.asyncio
async def test_number_that_was_never_verified_cannot_sign_in(client, otp):
    admin, _ = await create_real_admin(roles=["SUPER_ADMIN"])
    phone = new_phone()
    await _update(admin.id, phone=phone)

    client.post(f"{AUTH}/otp/request", json={"phone": phone})
    assert otp.delivered == []


@pytest.mark.asyncio
async def test_outage_is_not_reported_as_a_wrong_code(client, otp, monkeypatch):
    async def unavailable(**_):
        raise ExternalServiceException("auth-service is unavailable")

    monkeypatch.setattr(otp, "verify_otp", unavailable)
    response = client.post(f"{AUTH}/otp/verify", json={"phone": new_phone(), "code": "123456"})
    assert response.status_code == 502


@pytest.mark.asyncio
async def test_cooldown_is_passed_on_as_429(client, otp, monkeypatch):
    async def limited(**_):
        raise RateLimitException("internal wording")

    monkeypatch.setattr(otp, "request_otp", limited)
    response = client.post(f"{AUTH}/otp/request", json={"phone": new_phone()})
    assert response.status_code == 429
    assert "internal wording" not in response.text


# ---------------------------------------------------------------------------
# Enrolment
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_existing_admin_enrols_and_then_signs_in_by_sms(client, otp):
    """Every admin created before passwords were removed takes this path."""
    admin, _ = await create_real_admin(roles=["ANALYST"])
    await _update(admin.id, password_hash="$argon2id$legacy", password_reset_required=True)
    phone = new_phone()

    token = _enrollment_token(client, otp, admin.email)
    assert client.post(
        f"{AUTH}/enroll/phone/request", json={"enrollment_token": token, "phone": phone}
    ).status_code == 200
    done = client.post(f"{AUTH}/enroll/phone/verify", json={"enrollment_token": token, "code": otp.CODE})
    assert done.status_code == 200, done.text
    assert done.json()["data"]["admin"]["phone_enrolled"] is True

    client.post(f"{AUTH}/otp/request", json={"phone": phone})
    assert client.post(f"{AUTH}/otp/verify", json={"phone": phone, "code": otp.CODE}).status_code == 200
    # The session is spent.
    again = client.post(f"{AUTH}/enroll/phone/request", json={"enrollment_token": token, "phone": new_phone()})
    assert again.status_code == 401


@pytest.mark.asyncio
async def test_mailbox_access_does_not_get_past_an_enrolled_number(client, otp):
    admin = await create_enrolled_admin(roles=["SUPER_ADMIN"])

    responses = [
        client.post(f"{AUTH}/enroll/request", json={"email": e})
        for e in (admin.email, f"nobody-{uuid.uuid4().hex[:8]}@example.com")
    ]

    assert otp.delivered == []
    assert responses[0].status_code == responses[1].status_code == 200
    assert responses[0].json()["message"] == responses[1].json()["message"]
    verify = client.post(f"{AUTH}/enroll/verify", json={"email": admin.email, "code": otp.CODE})
    assert verify.status_code == 401


@pytest.mark.asyncio
async def test_an_open_enrolment_stops_working_once_a_number_is_set(client, otp):
    admin, _ = await create_real_admin(roles=["ANALYST"])
    token = _enrollment_token(client, otp, admin.email)
    await _update(admin.id, phone=new_phone(), phone_verified_at=datetime.now(timezone.utc))

    response = client.post(f"{AUTH}/enroll/phone/request", json={"enrollment_token": token, "phone": new_phone()})
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_cannot_enrol_a_number_another_admin_uses(client, otp):
    taken = await create_enrolled_admin(roles=["ANALYST"])
    admin, _ = await create_real_admin(roles=["ANALYST"])
    token = _enrollment_token(client, otp, admin.email)

    client.post(f"{AUTH}/enroll/phone/request", json={"enrollment_token": token, "phone": taken.phone})
    response = client.post(f"{AUTH}/enroll/phone/verify", json={"enrollment_token": token, "code": otp.CODE})
    assert response.status_code == 409


def test_made_up_enrolment_token_is_rejected(client, otp):
    for path, extra in (("request", {"phone": new_phone()}), ("verify", {"code": "123456"})):
        response = client.post(f"{AUTH}/enroll/phone/{path}", json={"enrollment_token": "made-up", **extra})
        assert response.status_code == 401
        assert response.json()["errors"][0]["code"] == "ENROLLMENT_SESSION_INVALID"


@pytest.mark.asyncio
async def test_new_admin_has_no_usable_password(client):
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])
    email = f"created-{uuid.uuid4().hex[:8]}@example.com"
    response = client.post("/api/v1/admin/admins", headers=auth_header(token), json={"email": email, "name": "New"})
    assert response.status_code == 200
    assert response.json()["data"]["phone_enrolled"] is False
    async with _own_session() as session:
        assert (await AdminUserRepository(session).get_by_email(email)).password_hash == UNUSABLE_PASSWORD_HASH


# ---------------------------------------------------------------------------
# No password way in
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("path", [
    "auth/login", "auth/password/forgot", "auth/password/reset", f"admins/{uuid.uuid4()}/force-password-reset",
])
def test_password_endpoints_are_gone(client, path):
    response = client.post(f"/api/v1/admin/{path}", json={"email": "a@example.com", "password": "whatever-1"})
    assert response.status_code == 410
    assert response.json()["errors"][0]["code"] == "PASSWORD_AUTH_REMOVED"


def test_no_request_or_response_has_a_password_field():
    schemas = app.openapi()["components"]["schemas"]
    assert [
        f"{name}.{field}"
        for name, schema in schemas.items() for field in schema.get("properties", {}) if "password" in field.lower()
    ] == []

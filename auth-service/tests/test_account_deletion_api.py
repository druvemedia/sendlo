"""End-to-end API tests for Sendlo V1.1 account deletion — every new
creator, public and internal endpoint, through the real app (real
Postgres/Redis/RabbitMQ; only the email/SMS boundary is faked), per the
repo's "every new public endpoint gets an integration test" rule.

Time travel: committed rows are moved in time with plain SQL (all three
deadline columns shifted together, so the exact 7/14-day CHECK constraints
hold). The rules under test then run against the real database clock.
"""

import asyncio
import time
import uuid
from datetime import datetime

import pytest
import redis as sync_redis
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

import app.api.deps as deps
from app.core.config import get_settings
from app.main import app
from app.repositories.user_repository import UserRepository
from app.services.email_sender import EmailSender
from app.services.restriction_enforcement import AccountDeletionUnavailableException
from app.services.sms_sender import SmsSender
from sendlo_shared.security import create_access_token

settings = get_settings()

_CREATOR_AND_PUBLIC_ROUTES = [
    ("post", "/api/v1/auth/me/deletion-request/otp"),
    ("post", "/api/v1/auth/me/deletion-request"),
    ("post", "/api/v1/auth/public/deletion-request/otp"),
    ("post", "/api/v1/auth/public/deletion-request/verify"),
    ("get", "/api/v1/auth/public/deletion-request"),
    ("post", "/api/v1/auth/public/deletion-request"),
    ("post", "/api/v1/auth/public/deletion-request/cancel"),
]


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _reset_redis():
    sync_redis.Redis.from_url(settings.redis_url).flushdb()
    yield


@pytest.fixture(autouse=True)
def captured(monkeypatch):
    sent = {"email": {}, "phone": {}, "notices": []}

    async def fake_otp_email(self, *, to, code):
        sent["email"][to] = code

    async def fake_notice(self, *, to, message):
        sent["notices"].append(to)

    async def fake_otp_sms(self, *, phone, code):
        sent["phone"][phone] = code

    monkeypatch.setattr(EmailSender, "send_otp_email", fake_otp_email)
    monkeypatch.setattr(EmailSender, "send_security_notice", fake_notice)
    monkeypatch.setattr(SmsSender, "send_otp_sms", fake_otp_sms)
    return sent


class _Enforcement:
    """Stands in for the seven gated services (the real check: `test_restriction_enforcement.py`)."""

    def __init__(self) -> None:
        self.confirmed, self.asked = True, 0

    async def require_confirmed(self) -> None:
        self.asked += 1
        if not self.confirmed:
            raise AccountDeletionUnavailableException()


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(deps, "restriction_enforcement", _Enforcement())
    monkeypatch.setattr(settings, "account_deletion_enabled", True)


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def _sql(statement: str, params: dict | None = None):
    """Run one committed statement on a throwaway engine (not the app's
    loop-bound pool) and return the first column of the first row, if any."""

    async def run():
        engine = create_async_engine(settings.database_url)
        try:
            async with engine.begin() as conn:
                result = await conn.execute(text(statement), params or {})
                return result.scalar() if result.returns_rows else None
        finally:
            await engine.dispose()

    return asyncio.run(run())


def _shift(request_id: str, offset: str) -> None:
    _sql(
        "UPDATE auth.account_deletion_requests SET "
        "requested_at = now() + CAST(CAST(:o AS text) AS interval), "
        "cancel_until = now() + CAST(CAST(:o AS text) AS interval) + interval '7 days', "
        "deadline_at  = now() + CAST(CAST(:o AS text) AS interval) + interval '14 days' WHERE id = :id",
        {"o": offset, "id": request_id},
    )


def _admin_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {settings.admin_service_credential}",
        "X-Admin-Service-Identity": "admin-service",
        "X-Admin-User-ID": "super-admin-test",
    }


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _wait_for(store: dict, key: str) -> str:
    """Codes that could be a decoy are sent in the background."""
    deadline = time.monotonic() + 5
    while key not in store and time.monotonic() < deadline:
        time.sleep(0.01)
    return store[key]


def _register(client, captured, *, email=None, phone=None):
    email = email or f"del-api-{uuid.uuid4().hex[:10]}@example.com"
    phone = phone or f"+9197{uuid.uuid4().int % 10**8:08d}"
    start = client.post("/api/v1/auth/register/start", json={"name": "Del", "phone": phone})
    assert start.status_code in (200, 201, 202), start.text
    rid = start.json()["data"]["registration_id"]
    assert client.post(
        "/api/v1/auth/register/verify-otp",
        json={"registration_id": rid, "channel": "phone", "code": captured["phone"].pop(phone)},
    ).status_code == 200
    assert client.post("/api/v1/auth/register/add-identifier", json={"registration_id": rid, "email": email}).status_code == 200
    assert client.post(
        "/api/v1/auth/register/verify-otp",
        json={"registration_id": rid, "channel": "email", "code": captured["email"].pop(email)},
    ).status_code == 200
    tokens = client.post("/api/v1/auth/register/complete", json={"registration_id": rid}).json()["data"]
    return tokens, email, phone


def _can_login(client, captured, identifier) -> bool:
    """True if a sign-in code is sent to the account's number and works."""
    phone = _sql("SELECT phone FROM auth.users WHERE email = :e", {"e": identifier}) if "@" in identifier else identifier
    captured["phone"].pop(phone, None)
    sync_redis.Redis.from_url(settings.redis_url).delete(f"otp:cooldown:login_phone:{phone}")
    assert client.post("/api/v1/auth/login/otp/request", json={"phone": phone}).status_code == 200
    time.sleep(0.2)
    code = captured["phone"].pop(phone, None)
    if code is None:
        return False
    return client.post("/api/v1/auth/login/otp/verify", json={"phone": phone, "code": code}).status_code == 200


def _reverify(client, captured, tokens, phone) -> str:
    response = client.post("/api/v1/auth/me/deletion-request/otp", headers=_bearer(tokens["access_token"]))
    assert response.status_code == 202, response.text
    assert response.json()["data"]["channel"] == "phone"
    return captured["phone"].pop(phone)


def _public_token(client, captured, identifier):
    assert client.post("/api/v1/auth/public/deletion-request/otp", json={"identifier": identifier}).status_code == 202
    code = _wait_for(captured["email" if "@" in identifier else "phone"], identifier)
    response = client.post("/api/v1/auth/public/deletion-request/verify", json={"identifier": identifier, "code": code})
    assert response.status_code == 200, response.text
    return response.json()["data"]["deletion_token"]


def _token_headers(token: str) -> dict[str, str]:
    return {"X-Deletion-Token": token}


# ---------------------------------------------------------------------------
# Feature flag
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("method,path", _CREATOR_AND_PUBLIC_ROUTES)
def test_flag_off_by_default_every_creator_and_public_route_is_404(client, method, path):
    assert settings.account_deletion_enabled is False
    response = getattr(client, method)(path, json={}) if method == "post" else client.get(path)
    assert response.status_code == 404


def test_internal_review_routes_are_not_gated_so_requests_cannot_be_stranded(client):
    response = client.get("/api/v1/internal/deletion-requests", headers=_admin_headers())
    assert response.status_code == 200


# ---------------------------------------------------------------------------
# In-app request
# ---------------------------------------------------------------------------
def test_in_app_request_with_sms_code_restricts_account_immediately(client, captured, enabled):
    tokens, _, phone = _register(client, captured)
    code = _reverify(client, captured, tokens, phone)

    response = client.post(
        "/api/v1/auth/me/deletion-request", json={"otp_code": code}, headers=_bearer(tokens["access_token"])
    )
    assert response.status_code == 202, response.text
    data = response.json()["data"]
    assert data["status"] == "PENDING" and data["channel"] == "APP" and data["can_cancel"] is True
    requested = datetime.fromisoformat(data["requested_at"])
    assert (datetime.fromisoformat(data["cancel_until"]) - requested).days == 7
    assert (datetime.fromisoformat(data["deadline_at"]) - requested).days == 14
    assert "user_id" not in data and "user_reason" not in data  # creator view is minimal

    # Restricted on every path: refresh, login, and auth-service's own JWT routes.
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 401
    assert not _can_login(client, captured, phone)
    assert client.get("/api/v1/auth/me", headers=_bearer(tokens["access_token"])).status_code == 401

    # A repeated submission returns the same open request, never a second one.
    again = client.post(
        "/api/v1/auth/me/deletion-request", json={"otp_code": code}, headers=_bearer(tokens["access_token"])
    )
    assert again.status_code == 200 and again.json()["data"]["id"] == data["id"]


def test_in_app_request_requires_correct_reverification(client, captured, enabled):
    tokens, _, _ = _register(client, captured)
    headers = _bearer(tokens["access_token"])

    assert client.post("/api/v1/auth/me/deletion-request", json={}, headers=headers).status_code == 422
    # A password is no longer a way to confirm.
    assert client.post("/api/v1/auth/me/deletion-request", json={"password": "correcthorse123"}, headers=headers).status_code == 422
    assert client.post("/api/v1/auth/me/deletion-request", json={"otp_code": "000000"}, headers=headers).status_code == 401
    # Nothing was created by the failed attempts: the account is not restricted.
    assert client.get("/api/v1/auth/me", headers=headers).status_code == 200
    assert client.post("/api/v1/auth/me/deletion-request", headers={}, json={"otp_code": "000000"}).status_code == 401  # no JWT


def test_in_app_request_for_account_without_phone_uses_the_email_code(client, captured, enabled):
    email = f"del-oauth-{uuid.uuid4().hex[:10]}@example.com"

    async def make_user():
        engine = create_async_engine(settings.database_url)
        try:
            async with AsyncSession(engine, expire_on_commit=False) as session:
                user = await UserRepository(session).create_verified_user(name="OAuth Only", email=email)
                await session.commit()
                return user.id
        finally:
            await engine.dispose()

    user_id = asyncio.run(make_user())
    access = create_access_token(
        subject=str(user_id), secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        session_id=str(uuid.uuid4()), issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )

    assert client.post("/api/v1/auth/me/deletion-request/otp", headers=_bearer(access)).status_code == 202
    code = captured["email"][email]
    response = client.post("/api/v1/auth/me/deletion-request", json={"otp_code": code}, headers=_bearer(access))
    assert response.status_code == 202, response.text
    assert response.json()["data"]["status"] == "PENDING"


# ---------------------------------------------------------------------------
# Public (no JWT) request, status, cancellation
# ---------------------------------------------------------------------------
def test_public_otp_does_not_reveal_whether_an_account_exists(client, captured, enabled):
    unknown = f"nobody-{uuid.uuid4().hex[:10]}@example.com"
    response = client.post("/api/v1/auth/public/deletion-request/otp", json={"identifier": unknown})
    assert response.status_code == 202
    assert unknown not in captured["email"]
    verify = client.post("/api/v1/auth/public/deletion-request/verify", json={"identifier": unknown, "code": "123456"})
    assert verify.status_code == 401


def test_public_full_flow_request_status_cancel_and_access_restored(client, captured, enabled):
    _, _, phone = _register(client, captured)
    token = _public_token(client, captured, phone)  # phone channel works too
    headers = _token_headers(token)

    assert client.get("/api/v1/auth/public/deletion-request", headers=headers).json()["data"]["request"] is None

    created = client.post("/api/v1/auth/public/deletion-request", json={"reason": "No longer needed"}, headers=headers)
    assert created.status_code == 202
    request_id = created.json()["data"]["id"]
    assert created.json()["data"]["channel"] == "WEB"
    assert not _can_login(client, captured, phone)  # restricted

    status = client.get("/api/v1/auth/public/deletion-request", headers=headers).json()["data"]["request"]
    assert status["id"] == request_id and status["status"] == "PENDING" and status["can_cancel"] is True

    duplicate = client.post("/api/v1/auth/public/deletion-request", json={}, headers=headers)
    assert duplicate.status_code == 200 and duplicate.json()["data"]["id"] == request_id

    cancelled = client.post("/api/v1/auth/public/deletion-request/cancel", headers=headers)
    assert cancelled.status_code == 200
    assert cancelled.json()["data"]["status"] == "CANCELLED"
    assert _can_login(client, captured, phone)  # restriction lifted (fresh login)


# ---------------------------------------------------------------------------
# Audit AD-05: no new request unless every gated service enforces restrictions
# ---------------------------------------------------------------------------
@pytest.fixture
def enforcement(enabled):
    return deps.restriction_enforcement


def _refusal(response) -> dict:
    body = response.json()
    assert response.status_code == 503 and body["message"] == (
        "Account deletion is temporarily unavailable. Please try again later.")
    return {k: v for k, v in body.items() if k not in ("metadata", "request_id")}


def test_a_new_in_app_request_is_refused_without_enforcement_and_the_code_stays_usable(
    client, captured, enabled, enforcement
):
    tokens, _, phone = _register(client, captured)
    code = _reverify(client, captured, tokens, phone)
    headers = _bearer(tokens["access_token"])
    enforcement.confirmed = False

    _refusal(client.post("/api/v1/auth/me/deletion-request", json={"otp_code": code}, headers=headers))
    assert client.get("/api/v1/auth/me", headers=headers).status_code == 200  # not restricted, still signed in
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 200

    enforcement.confirmed = True
    again = client.post("/api/v1/auth/me/deletion-request", json={"otp_code": code}, headers=headers)
    assert again.status_code == 202, again.text


def test_a_new_public_request_is_refused_without_enforcement(client, captured, enabled, enforcement):
    _, _, phone = _register(client, captured)
    headers = _token_headers(_public_token(client, captured, phone))
    enforcement.confirmed = False

    _refusal(client.post("/api/v1/auth/public/deletion-request", json={}, headers=headers))
    assert client.get("/api/v1/auth/public/deletion-request", headers=headers).json()["data"]["request"] is None
    assert _can_login(client, captured, phone)


def test_missing_enforcement_does_not_reveal_whether_an_account_exists(client, captured, enabled, enforcement):
    _, _, phone = _register(client, captured)
    unknown = f"+9196{uuid.uuid4().int % 10**8:08d}"

    def ask(identifier: str) -> list[tuple[int, object]]:
        sent = client.post("/api/v1/auth/public/deletion-request/otp", json={"identifier": identifier})
        wrong = client.post("/api/v1/auth/public/deletion-request/verify",
                            json={"identifier": identifier, "code": "000000"})
        create = client.post("/api/v1/auth/public/deletion-request", json={}, headers=_token_headers("guessed"))
        return [(r.status_code, r.json()["message"]) for r in (sent, wrong, create)]

    enforcement.confirmed = False
    assert ask(phone) == ask(unknown)
    assert enforcement.asked == 0  # nobody without a verified code gets as far as the check


def test_an_open_request_can_be_seen_and_cancelled_without_enforcement(client, captured, enabled, enforcement):
    _, _, phone = _register(client, captured)
    headers = _token_headers(_public_token(client, captured, phone))
    created = client.post("/api/v1/auth/public/deletion-request", json={}, headers=headers)
    assert created.status_code == 202
    enforcement.confirmed = False

    repeated = client.post("/api/v1/auth/public/deletion-request", json={}, headers=headers)
    assert repeated.status_code == 200 and repeated.json()["data"]["id"] == created.json()["data"]["id"]
    assert client.get("/api/v1/auth/public/deletion-request", headers=headers).status_code == 200
    assert client.post("/api/v1/auth/public/deletion-request/cancel", headers=headers).status_code == 200


def test_public_cancel_after_window_is_409_with_current_status(client, captured, enabled):
    _, email, _ = _register(client, captured)
    headers = _token_headers(_public_token(client, captured, email))
    request_id = client.post("/api/v1/auth/public/deletion-request", json={}, headers=headers).json()["data"]["id"]
    _shift(request_id, "-8 days")  # cancel_until is now in the past (DB clock)

    status = client.get("/api/v1/auth/public/deletion-request", headers=headers).json()["data"]["request"]
    assert status["can_cancel"] is False
    response = client.post("/api/v1/auth/public/deletion-request/cancel", headers=headers)
    assert response.status_code == 409
    assert response.json()["errors"] == [{"field": "status", "message": "PENDING"}]
    assert not _can_login(client, captured, email)  # still restricted


def test_public_cancel_after_early_approval_within_window_succeeds(client, captured, enabled):
    _, email, _ = _register(client, captured)
    headers = _token_headers(_public_token(client, captured, email))
    request_id = client.post("/api/v1/auth/public/deletion-request", json={}, headers=headers).json()["data"]["id"]
    assert client.post(f"/api/v1/internal/deletion-requests/{request_id}/approve", headers=_admin_headers()).status_code == 200
    _shift(request_id, "-6 days")  # day 6

    response = client.post("/api/v1/auth/public/deletion-request/cancel", headers=headers)
    assert response.status_code == 200 and response.json()["data"]["status"] == "CANCELLED"


def test_public_token_is_required_and_verified(client, enabled):
    assert client.get("/api/v1/auth/public/deletion-request").status_code == 401
    forged = {"X-Deletion-Token": f"{uuid.uuid4()}.{'0' * 64}"}
    assert client.get("/api/v1/auth/public/deletion-request", headers=forged).status_code == 401
    assert client.post("/api/v1/auth/public/deletion-request/cancel", headers=forged).status_code == 401


def test_recovery_code_cannot_be_used_for_deletion(client, captured, enabled):
    _, email, _ = _register(client, captured)
    assert client.post("/api/v1/auth/recovery/request", json={"email": email}).status_code == 200
    recovery_code = _wait_for(captured["email"], email)
    response = client.post("/api/v1/auth/public/deletion-request/verify", json={"identifier": email, "code": recovery_code})
    assert response.status_code == 401  # separate OTP namespace


# ---------------------------------------------------------------------------
# Super Admin review (internal; SUPER_ADMIN enforced in admin-service)
# ---------------------------------------------------------------------------
def _pending_request(client, captured):
    _, email, _ = _register(client, captured)
    headers = _token_headers(_public_token(client, captured, email))
    data = client.post("/api/v1/auth/public/deletion-request", json={"reason": "bye"}, headers=headers).json()["data"]
    return data["id"], email


def test_internal_routes_require_the_service_credential(client):
    assert client.get("/api/v1/internal/deletion-requests").status_code == 401
    assert client.post(f"/api/v1/internal/deletion-requests/{uuid.uuid4()}/approve").status_code == 401


def test_admin_list_detail_and_open_request_lookup(client, captured, enabled):
    request_id, _ = _pending_request(client, captured)

    listing = client.get("/api/v1/internal/deletion-requests", params={"status": "PENDING"}, headers=_admin_headers())
    assert listing.status_code == 200
    assert request_id in {item["id"] for item in listing.json()["data"]}
    assert client.get("/api/v1/internal/deletion-requests", params={"status": "BOGUS"}, headers=_admin_headers()).status_code == 422

    detail = client.get(f"/api/v1/internal/deletion-requests/{request_id}", headers=_admin_headers()).json()["data"]
    assert detail["user_reason"] == "bye" and detail["is_review_overdue"] is False
    assert [e["to_status"] for e in detail["events"]] == ["PENDING"]

    user_id = detail["user_id"]
    open_request = client.get(f"/api/v1/internal/users/{user_id}/deletion-request", headers=_admin_headers())
    assert open_request.json()["data"]["id"] == request_id
    assert client.get(f"/api/v1/internal/deletion-requests/{uuid.uuid4()}", headers=_admin_headers()).status_code == 404


def test_admin_approve_is_a_decision_only_and_repeat_is_409(client, captured, enabled):
    request_id, email = _pending_request(client, captured)
    approved = client.post(f"/api/v1/internal/deletion-requests/{request_id}/approve", headers=_admin_headers())
    assert approved.status_code == 200
    data = approved.json()["data"]
    assert data["status"] == "APPROVED" and data["decided_by_admin_id"] == "super-admin-test"
    assert data["deletion_started_at"] is None and data["can_cancel"] is True
    assert [e["actor_type"] for e in data["events"]] == ["USER", "ADMIN"]
    assert not _can_login(client, captured, email)  # still restricted, not deleted

    again = client.post(f"/api/v1/internal/deletion-requests/{request_id}/approve", headers=_admin_headers())
    assert again.status_code == 409 and again.json()["errors"][0]["message"] == "APPROVED"
    reject = client.post(
        f"/api/v1/internal/deletion-requests/{request_id}/reject", json={"reason_code": "LEGAL_HOLD"}, headers=_admin_headers()
    )
    assert reject.status_code == 409  # an approved request cannot be rejected


def test_admin_reject_only_with_predefined_reason_and_lifts_restriction(client, captured, enabled):
    request_id, email = _pending_request(client, captured)
    bad = client.post(
        f"/api/v1/internal/deletion-requests/{request_id}/reject", json={"reason_code": "RETENTION_OFFER"}, headers=_admin_headers()
    )
    assert bad.status_code == 422

    ok = client.post(
        f"/api/v1/internal/deletion-requests/{request_id}/reject",
        json={"reason_code": "OPEN_PAYMENT_DISPUTE", "note": "chargeback open"},
        headers=_admin_headers(),
    )
    assert ok.status_code == 200
    assert ok.json()["data"]["status"] == "REJECTED"
    assert _can_login(client, captured, email)


def test_admin_decisions_refused_after_the_deadline(client, captured, enabled):
    request_id, _ = _pending_request(client, captured)
    _shift(request_id, "-14 days")
    detail = client.get(f"/api/v1/internal/deletion-requests/{request_id}", headers=_admin_headers()).json()["data"]
    assert detail["is_review_overdue"] is True
    assert client.post(f"/api/v1/internal/deletion-requests/{request_id}/approve", headers=_admin_headers()).status_code == 409


# ---------------------------------------------------------------------------
# Bypass protection through the existing admin routes
# ---------------------------------------------------------------------------
def test_restore_and_purge_refused_while_request_open(client, captured, enabled):
    request_id, _ = _pending_request(client, captured)
    user_id = client.get(f"/api/v1/internal/deletion-requests/{request_id}", headers=_admin_headers()).json()["data"]["user_id"]

    soft = client.request("DELETE", f"/api/v1/internal/users/{user_id}", json={"reason": "test"}, headers=_admin_headers())
    assert soft.status_code == 200
    assert client.post(f"/api/v1/internal/users/{user_id}/restore", headers=_admin_headers()).status_code == 409
    assert client.delete(f"/api/v1/internal/users/{user_id}/purge", headers=_admin_headers()).status_code == 409
    assert client.get(f"/api/v1/internal/users/{user_id}", headers=_admin_headers()).status_code == 200  # still exists


def test_activate_does_not_lift_deletion_restriction(client, captured, enabled):
    request_id, email = _pending_request(client, captured)
    user_id = client.get(f"/api/v1/internal/deletion-requests/{request_id}", headers=_admin_headers()).json()["data"]["user_id"]
    for active in (False, True):
        response = client.patch(
            f"/api/v1/internal/users/{user_id}/status", json={"is_active": active, "reason": "t"}, headers=_admin_headers()
        )
        assert response.status_code == 200
    assert not _can_login(client, captured, email)


# ---------------------------------------------------------------------------
# B9: re-registration with a soft-deleted account's identifiers
# ---------------------------------------------------------------------------
def test_register_with_soft_deleted_phone_is_409_not_500(client, captured):
    _, email, phone = _register(client, captured)
    user_id = _user_id_for(email)
    assert client.request(
        "DELETE", f"/api/v1/internal/users/{user_id}", json={"reason": "t"}, headers=_admin_headers()
    ).status_code == 200
    sync_redis.Redis.from_url(settings.redis_url).flushdb()  # resend cooldown

    start = client.post("/api/v1/auth/register/start", json={"name": "Again", "phone": phone})
    assert start.status_code == 201  # says nothing yet
    response = client.post(
        "/api/v1/auth/register/verify-otp",
        json={"registration_id": start.json()["data"]["registration_id"], "channel": "phone", "code": captured["phone"][phone]},
    )
    assert response.status_code == 409


def test_register_complete_losing_the_uniqueness_race_is_409_not_500(client, captured):
    email = f"del-race-reg-{uuid.uuid4().hex[:10]}@example.com"
    phone = f"+9196{uuid.uuid4().int % 10**8:08d}"
    rid = client.post("/api/v1/auth/register/start", json={"name": "Race", "phone": phone}).json()["data"]["registration_id"]
    client.post("/api/v1/auth/register/verify-otp", json={"registration_id": rid, "channel": "phone", "code": captured["phone"][phone]})
    client.post("/api/v1/auth/register/add-identifier", json={"registration_id": rid, "email": email})
    client.post("/api/v1/auth/register/verify-otp", json={"registration_id": rid, "channel": "email", "code": captured["email"][email]})

    # Someone else takes the email between verification and the final step.
    _sql(
        "INSERT INTO auth.users (id, name, email, is_active) VALUES (:id, 'Other', :e, true)",
        {"id": uuid.uuid4(), "e": email},
    )
    response = client.post("/api/v1/auth/register/complete", json={"registration_id": rid})
    assert response.status_code == 409, response.text


# ---------------------------------------------------------------------------
# V1.1.2 worker-facing internal routes
# ---------------------------------------------------------------------------
def test_worker_routes_require_the_service_credential(client):
    for path in (
        "/api/v1/internal/deletion-requests/auto-approve-due",
        "/api/v1/internal/deletion-requests/start-due",
        f"/api/v1/internal/deletion-requests/{uuid.uuid4()}/complete",
    ):
        assert client.post(path).status_code == 401
    assert client.get("/api/v1/internal/deletion-requests/stats").status_code == 401


def test_worker_routes_auto_approve_then_start_then_complete(client, captured, enabled):
    request_id, _ = _pending_request(client, captured)
    h = _admin_headers()

    # Day 13: neither sweep may touch it.
    _shift(request_id, "-13 days")
    assert request_id not in client.post("/api/v1/internal/deletion-requests/auto-approve-due", headers=h).json()["data"]["approved_ids"]
    assert request_id not in {s["id"] for s in client.post("/api/v1/internal/deletion-requests/start-due", headers=h).json()["data"]["started"]}

    # Day 14: auto-approved (system), and since day 7 has passed it may start.
    _shift(request_id, "-14 days")
    approved = client.post("/api/v1/internal/deletion-requests/auto-approve-due", headers=h).json()["data"]["approved_ids"]
    assert request_id in approved
    complete_too_early = client.post(f"/api/v1/internal/deletion-requests/{request_id}/complete", headers=h)
    assert complete_too_early.status_code == 409  # APPROVED: deletion never started

    started = client.post("/api/v1/internal/deletion-requests/start-due", headers=h).json()["data"]["started"]
    entry = next(s for s in started if s["id"] == request_id)
    assert entry["user_id"] is not None

    done = client.post(f"/api/v1/internal/deletion-requests/{request_id}/complete", headers=h)
    assert done.status_code == 200 and done.json()["data"]["status"] == "COMPLETED"
    again = client.post(f"/api/v1/internal/deletion-requests/{request_id}/complete", headers=h)
    assert again.status_code == 409 and again.json()["errors"][0]["message"] == "COMPLETED"

    detail = client.get(f"/api/v1/internal/deletion-requests/{request_id}", headers=h).json()["data"]
    assert [(e["to_status"], e["actor_type"]) for e in detail["events"]] == [
        ("PENDING", "USER"), ("APPROVED", "SYSTEM"), ("DELETING", "SYSTEM"), ("COMPLETED", "SYSTEM")
    ]


def test_worker_stats_route_returns_counts_only(client, captured, enabled):
    _pending_request(client, captured)
    response = client.get("/api/v1/internal/deletion-requests/stats", headers=_admin_headers())
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["pending"] >= 1
    assert set(data) == {
        "pending", "pending_review_overdue", "approved_awaiting_window", "approved_ready_to_start",
        "approved_start_overdue", "deleting", "server_time",
        "notifications_pending", "notifications_dead",  # V1.1.4 (additive)
    }


# ---------------------------------------------------------------------------
# V1.1.4: progress in the public status view; abuse protection
# ---------------------------------------------------------------------------
def test_public_status_shows_progress_scheduled_before_deletion(client, captured, enabled):
    _, email, _ = _register(client, captured)
    headers = _token_headers(_public_token(client, captured, email))
    client.post("/api/v1/auth/public/deletion-request", json={}, headers=headers)
    request = client.get("/api/v1/auth/public/deletion-request", headers=headers).json()["data"]["request"]
    states = {row["code"]: row["state"] for row in request["progress"]}
    assert states["review_customer_data"] == "scheduled" and states["account_access"] == "scheduled"
    assert states["account"] == "scheduled"  # nothing claimed deleted before deletion starts
    assert all(row["label"] for row in request["progress"])


def test_public_otp_is_rate_limited_per_ip(client, enabled):
    statuses = [
        client.post("/api/v1/auth/public/deletion-request/otp", json={"identifier": f"x{i}@example.com"}).status_code
        for i in range(12)
    ]
    assert statuses[:10] == [202] * 10 and 429 in statuses[10:]


# ---------------------------------------------------------------------------
# D6 (2026-11-06): the deleted identity loses all access; a re-registration
# with the same email AND phone is a brand-new identity that inherits nothing.
# ---------------------------------------------------------------------------
def test_after_identity_purge_old_credentials_are_dead_and_re_registration_is_a_new_identity(
    client, captured, enabled
):
    tokens, email, phone = _register(client, captured)
    old_access, old_refresh = tokens["access_token"], tokens["refresh_token"]
    old_user_id = client.get("/api/v1/auth/me", headers=_bearer(old_access)).json()["data"]["id"]
    headers = _token_headers(_public_token(client, captured, email))
    request_id = client.post("/api/v1/auth/public/deletion-request", json={}, headers=headers).json()["data"]["id"]
    h = _admin_headers()

    # Lifecycle by the DB clock: day 15 → auto-approved → started (point of no return).
    _shift(request_id, "-15 days")
    approved = client.post("/api/v1/internal/deletion-requests/auto-approve-due", headers=h).json()["data"]
    assert request_id in approved["approved_ids"]
    started = client.post("/api/v1/internal/deletion-requests/start-due", headers=h).json()["data"]["started"]
    assert any(s["id"] == request_id for s in started)

    # The worker's final identity step.
    purge = client.delete(f"/api/v1/internal/users/{old_user_id}/purge", headers=h)
    assert purge.status_code == 200, purge.text
    assert client.post(f"/api/v1/internal/deletion-requests/{request_id}/complete", headers=h).status_code == 200

    # Every old credential is dead.
    assert not _can_login(client, captured, phone)
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": old_refresh}).status_code == 401
    assert client.get("/api/v1/auth/me", headers=_bearer(old_access)).status_code == 401

    # Same email AND phone again → a NEW identity; the old request is not linked to it.
    sync_redis.Redis.from_url(settings.redis_url).flushdb()  # OTP resend cooldowns from the deletion flow
    new_tokens, _, _ = _register(client, captured, email=email, phone=phone)
    new_user_id = client.get("/api/v1/auth/me", headers=_bearer(new_tokens["access_token"])).json()["data"]["id"]
    assert new_user_id != old_user_id
    receipt = client.get(f"/api/v1/internal/deletion-requests/{request_id}", headers=h).json()["data"]
    assert receipt["status"] == "COMPLETED" and receipt["user_id"] is None  # receipt kept, link to identity gone
    listed = client.get(f"/api/v1/internal/deletion-requests?user_id={new_user_id}", headers=h).json()["data"]
    assert listed == []


# ---------------------------------------------------------------------------
# §5.7: the authoritative restriction snapshot for the outbound services
# ---------------------------------------------------------------------------
def test_restriction_snapshot_lists_open_requests_only_and_needs_the_service_credential(client, captured, enabled):
    service_headers = {"Authorization": f"Bearer {settings.admin_service_credential}"}
    assert client.get("/api/v1/internal/account-restrictions").status_code == 401
    assert client.get("/api/v1/internal/account-restrictions", headers={"Authorization": "Bearer wrong"}).status_code == 401

    tokens, email, _ = _register(client, captured)
    user_id = client.get("/api/v1/auth/me", headers=_bearer(tokens["access_token"])).json()["data"]["id"]
    snapshot = client.get("/api/v1/internal/account-restrictions", headers=service_headers).json()["data"]
    assert user_id not in snapshot["user_ids"] and snapshot["server_time"]

    headers = _token_headers(_public_token(client, captured, email))
    client.post("/api/v1/auth/public/deletion-request", json={}, headers=headers)
    body = client.get("/api/v1/internal/account-restrictions", headers=service_headers).json()
    assert user_id in body["data"]["user_ids"] and body["data"]["count"] == len(body["data"]["user_ids"])
    assert "@" not in str(body)  # ids only, never contact data

    client.post("/api/v1/auth/public/deletion-request/cancel", headers=headers)
    after = client.get("/api/v1/internal/account-restrictions", headers=service_headers).json()["data"]
    assert user_id not in after["user_ids"]  # restriction lifted on cancel


# ---------------------------------------------------------------------------
# H1.1b (2026-11-24): POST /internal/users/{id}/deletion-lock
# ---------------------------------------------------------------------------
def _user_id_for(email: str) -> str:
    return str(_sql("SELECT id FROM auth.users WHERE lower(email) = lower(:e)", {"e": email}))


def test_deletion_lock_refuses_login_refresh_and_jwt_routes_and_restore(client, captured):
    tokens, email, _ = _register(client, captured)
    user_id = _user_id_for(email)
    me = {"Authorization": f"Bearer {tokens['access_token']}"}
    assert client.get("/api/v1/auth/me", headers=me).status_code == 200

    locked = client.post(f"/api/v1/internal/users/{user_id}/deletion-lock", headers=_admin_headers())

    assert locked.status_code == 200, locked.text
    assert locked.json()["data"] == {"user_found": True, "locked": True, "already_locked": False}
    assert not _can_login(client, captured, email)
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 401
    assert client.get("/api/v1/auth/me", headers=me).status_code == 401
    assert client.request(
        "DELETE", f"/api/v1/internal/users/{user_id}", json={"reason": "t"}, headers=_admin_headers()
    ).status_code == 200
    assert client.post(f"/api/v1/internal/users/{user_id}/restore", headers=_admin_headers()).status_code == 409


def test_deletion_lock_is_idempotent_and_safe_after_the_identity_is_gone(client, captured):
    _, email, _ = _register(client, captured)
    user_id = _user_id_for(email)
    path = f"/api/v1/internal/users/{user_id}/deletion-lock"

    assert client.post(path, headers=_admin_headers()).json()["data"]["already_locked"] is False
    assert client.post(path, headers=_admin_headers()).json()["data"]["already_locked"] is True
    assert client.delete(f"/api/v1/internal/users/{user_id}/purge", headers=_admin_headers()).status_code == 200
    gone = client.post(path, headers=_admin_headers())
    assert gone.status_code == 200
    assert gone.json()["data"] == {"user_found": False, "locked": False, "already_locked": False}


def test_deletion_lock_requires_the_admin_service_credential(client, captured):
    tokens, email, _ = _register(client, captured)
    user_id = _user_id_for(email)
    response = client.post(
        f"/api/v1/internal/users/{user_id}/deletion-lock", headers={"Authorization": f"Bearer {tokens['access_token']}"}
    )
    assert response.status_code in (401, 403)
    assert _can_login(client, captured, email)  # nothing was locked


def test_deletion_lock_refused_while_a_self_service_request_is_open(client, captured, enabled):
    request_id, _ = _pending_request(client, captured)
    user_id = client.get(
        f"/api/v1/internal/deletion-requests/{request_id}", headers=_admin_headers()
    ).json()["data"]["user_id"]
    assert client.post(f"/api/v1/internal/users/{user_id}/deletion-lock", headers=_admin_headers()).status_code == 409


def test_a_locked_account_cannot_open_and_cancel_a_public_request_to_unlock_itself(client, captured, enabled):
    _, email, _ = _register(client, captured)
    user_id = _user_id_for(email)
    assert client.post(f"/api/v1/internal/users/{user_id}/deletion-lock", headers=_admin_headers()).status_code == 200

    token = _public_token(client, captured, email)
    created = client.post("/api/v1/auth/public/deletion-request", json={}, headers=_token_headers(token))

    assert created.status_code == 409, created.text
    assert not _can_login(client, captured, email)  # still locked


# ---------------------------------------------------------------------------
# H1 / H-1 (2026-11-24): a pre-lock token after identity deletion
# ---------------------------------------------------------------------------
def test_a_pre_lock_token_s_user_stays_in_the_snapshot_after_identity_deletion(client, captured):
    service_headers = {"Authorization": f"Bearer {settings.admin_service_credential}"}
    tokens, email, _ = _register(client, captured)  # access token issued BEFORE the lock
    user_id = _user_id_for(email)

    assert client.post(f"/api/v1/internal/users/{user_id}/deletion-lock", headers=_admin_headers()).status_code == 200
    assert user_id in client.get("/api/v1/internal/account-restrictions", headers=service_headers).json()["data"]["user_ids"]
    assert client.delete(f"/api/v1/internal/users/{user_id}/purge", headers=_admin_headers()).status_code == 200

    # The identity is gone; the still-unexpired pre-lock token is refused here …
    assert client.get("/api/v1/auth/me", headers=_bearer(tokens["access_token"])).status_code == 401
    # … and the id is STILL in the snapshot every outbound service gates on (before H1 it vanished here).
    body = client.get("/api/v1/internal/account-restrictions", headers=service_headers).json()["data"]
    assert user_id in body["user_ids"]

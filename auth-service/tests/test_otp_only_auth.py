"""Security tests for OTP-only authentication, through the real app and real
Postgres/Redis (only the SMS/email boundary is faked).

Covers: no account enumeration, replay, parallel guessing, expiry, resend
cooldown, rate-limit evasion, accounts from before the change, step-up for
sensitive actions, and that no password endpoint can sign anyone in.
"""

import asyncio
import time
import uuid

import httpx
import pytest
import redis as sync_redis
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings
from app.main import app
from app.services.email_sender import EmailSender
from app.services.sms_sender import SmsSender
from sendlo_shared.security import decode_token
from tests.test_auth_api import _login_via_api, _register_full_via_api, _unique_email, _unique_phone

settings = get_settings()
A = "/api/v1/auth"


@pytest.fixture(autouse=True)
def redis_sync():
    client = sync_redis.Redis.from_url(settings.redis_url, decode_responses=True)
    client.flushdb()
    return client


@pytest.fixture(autouse=True)
def captured(monkeypatch):
    sent = {"email": {}, "phone": {}, "notices": []}

    async def fake_otp_email(self, *, to, code):
        sent["email"][to] = code

    async def fake_notice(self, *, to, message):
        sent["notices"].append({"to": to, "message": message})

    async def fake_otp_sms(self, *, phone, code):
        sent["phone"][phone] = code

    monkeypatch.setattr(EmailSender, "send_otp_email", fake_otp_email)
    monkeypatch.setattr(EmailSender, "send_security_notice", fake_notice)
    monkeypatch.setattr(SmsSender, "send_otp_sms", fake_otp_sms)
    return sent


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def _sql(statement: str, **params):
    async def run():
        engine = create_async_engine(settings.database_url)
        try:
            async with engine.begin() as conn:
                result = await conn.execute(text(statement), params)
                return result.scalar() if result.returns_rows else None
        finally:
            await engine.dispose()

    return asyncio.run(run())


def _wait_for(store: dict, key: str) -> str:
    deadline = time.monotonic() + 5
    while key not in store and time.monotonic() < deadline:
        time.sleep(0.01)
    return store.pop(key)


def _bearer(tokens: dict) -> dict[str, str]:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


def _age_session(tokens: dict) -> None:
    """Move the session's sign-in time past the step-up window."""
    sid = decode_token(
        tokens["access_token"], secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    ).sid
    _sql("UPDATE auth.sessions SET created_at = now() - interval '2 hours' WHERE id = :sid", sid=uuid.UUID(sid))


def _legacy_user(*, phone=None, phone_verified=False) -> str:
    """An account from before the change: it has a password hash."""
    email = _unique_email()
    _sql(
        "INSERT INTO auth.users (id, name, email, phone, password_hash, is_active, email_verified_at, phone_verified_at) "
        "VALUES (:id, 'Legacy', :e, :p, '$argon2id$leftover', true, now(), CASE WHEN :v THEN now() END)",
        id=uuid.uuid4(), e=email, p=phone, v=phone_verified,
    )
    return email


# ------------------------------------------------------------------
# Sign-in
# ------------------------------------------------------------------
def test_login_issues_a_session_the_rest_of_the_platform_accepts(client, captured):
    _, _, phone = _register_full_via_api(client, captured)
    response = _login_via_api(client, captured, phone)

    assert response.status_code == 200
    tokens = response.json()["data"]
    assert set(tokens) == {"access_token", "refresh_token", "token_type", "expires_in"}
    claims = decode_token(
        tokens["access_token"], secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )
    assert claims.type == "access" and claims.sub and claims.sid
    assert client.get(f"{A}/me", headers=_bearer(tokens)).status_code == 200
    assert client.post(f"{A}/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 200


def test_login_accepts_a_national_format_number(client, captured):
    _, _, phone = _register_full_via_api(client, captured)
    assert client.post(f"{A}/login/otp/request", json={"phone": phone.removeprefix("+91")}).status_code == 200
    code = _wait_for(captured["phone"], phone)
    local = f"0{phone.removeprefix('+91')}"
    assert client.post(f"{A}/login/otp/verify", json={"phone": local, "code": code}).status_code == 200


def test_login_does_not_reveal_whether_a_number_has_an_account(client, captured, redis_sync):
    """Known, unknown, suspended and unverified numbers must be
    indistinguishable at every step, including the error after too many tries."""
    _, _, known = _register_full_via_api(client, captured)
    captured["phone"].clear()
    _, _, suspended = _register_full_via_api(client, captured)
    captured["phone"].clear()
    _sql("UPDATE auth.users SET is_active = false WHERE phone = :p", p=suspended)
    unverified = _unique_phone()
    _legacy_user(phone=unverified, phone_verified=False)
    unknown = _unique_phone()

    transcripts = {}
    for label, phone in {
        "known": known, "unknown": unknown, "suspended": suspended, "unverified": unverified,
    }.items():
        for key in redis_sync.scan_iter("ratelimit:auth-*"):
            redis_sync.delete(key)  # only the per-minute IP limits
        steps = [client.post(f"{A}/login/otp/request", json={"phone": phone})]
        steps.append(client.post(f"{A}/login/otp/request", json={"phone": phone}))  # cooldown
        steps += [client.post(f"{A}/login/otp/verify", json={"phone": phone, "code": "x"}) for _ in range(6)]
        transcripts[label] = [(r.status_code, r.json()["message"], r.json().get("errors")) for r in steps]

    assert [status for status, _, _ in transcripts["known"]] == [200, 429, 401, 401, 401, 401, 401, 429]
    assert transcripts["unknown"] == transcripts["suspended"] == transcripts["unverified"] == transcripts["known"]
    assert known in captured["phone"]
    assert not {unknown, suspended, unverified} & set(captured["phone"])


def test_code_cannot_be_replayed(client, captured):
    _, _, phone = _register_full_via_api(client, captured)
    captured["phone"].clear()
    client.post(f"{A}/login/otp/request", json={"phone": phone})
    body = {"phone": phone, "code": _wait_for(captured["phone"], phone)}

    assert client.post(f"{A}/login/otp/verify", json=body).status_code == 200
    replay = client.post(f"{A}/login/otp/verify", json=body)
    assert replay.status_code == 401
    assert replay.json()["errors"][0]["code"] == "OTP_EXPIRED"


def test_expired_code_is_rejected(client, captured, redis_sync):
    _, _, phone = _register_full_via_api(client, captured)
    captured["phone"].clear()
    client.post(f"{A}/login/otp/request", json={"phone": phone})
    code = _wait_for(captured["phone"], phone)
    key = f"otp:v2:login_phone:{phone}"
    assert 0 < redis_sync.ttl(key) <= settings.otp_expire_seconds
    redis_sync.pexpire(key, 1)
    time.sleep(0.05)

    response = client.post(f"{A}/login/otp/verify", json={"phone": phone, "code": code})
    assert response.status_code == 401
    assert response.json()["errors"][0]["code"] == "OTP_EXPIRED"


def test_a_code_only_works_for_its_own_purpose_and_number(client, captured):
    _, _, phone = _register_full_via_api(client, captured)
    _, _, other = _register_full_via_api(client, captured)
    captured["phone"].clear()
    client.post(f"{A}/login/otp/request", json={"phone": phone})
    client.post(f"{A}/login/otp/request", json={"phone": other})
    code = _wait_for(captured["phone"], phone)
    other_code = _wait_for(captured["phone"], other)
    if code != other_code:
        assert client.post(f"{A}/login/otp/verify", json={"phone": other, "code": code}).status_code == 401

    # A registration code for a number cannot sign in to its account.
    new_phone = _unique_phone()
    client.post(f"{A}/register/start", json={"name": "X", "phone": new_phone})
    registration_code = _wait_for(captured["phone"], new_phone)
    response = client.post(f"{A}/login/otp/verify", json={"phone": new_phone, "code": registration_code})
    assert response.status_code == 401


def test_rotating_the_forwarded_address_does_not_evade_the_ip_limit(client):
    """The app must take the address from the connection (set by uvicorn from
    the trusted proxy), never from the header itself."""
    statuses = [
        client.post(
            f"{A}/login/otp/request", json={"phone": _unique_phone()}, headers={"X-Forwarded-For": f"203.0.113.{i}"}
        ).status_code
        for i in range(12)
    ]
    assert statuses == [200] * 10 + [429] * 2


def test_number_formatting_does_not_evade_the_cooldown(client):
    phone = _unique_phone()
    national = phone.removeprefix("+91")
    spellings = [phone, national, f"0{national}", f"+91 {national[:5]} {national[5:]}", f"0091{national}"]
    statuses = [client.post(f"{A}/login/otp/request", json={"phone": p}).status_code for p in spellings]
    assert statuses[0] == 200 and set(statuses[1:]) <= {429, 422}


# ------------------------------------------------------------------
# Removed password endpoints
# ------------------------------------------------------------------
@pytest.mark.parametrize(
    "path", ["/login", "/register/set-password", "/password/forgot", "/password/reset", "/password/change"]
)
def test_password_endpoints_are_gone_for_everyone(client, captured, path):
    tokens, email, phone = _register_full_via_api(client, captured)
    bodies = [
        {"identifier": email, "password": "correcthorse123"},
        {"identifier": phone, "password": "correcthorse123", "new_password": "correcthorse123", "code": "000000"},
        {},
    ]
    for body in bodies:
        for headers in ({}, _bearer(tokens)):
            response = client.post(f"{A}{path}", json=body, headers=headers)
            assert response.status_code == 410
            assert response.json()["errors"][0]["code"] == "PASSWORD_AUTH_REMOVED"
            assert response.json()["data"] is None


def test_no_route_accepts_a_password():
    """Guards against one being added back: no request schema may have a
    password field."""
    schemas = app.openapi()["components"]["schemas"]
    offenders = [
        f"{name}.{field}"
        for name, schema in schemas.items()
        for field in schema.get("properties", {})
        if "password" in field.lower()
    ]
    assert offenders == []


# ------------------------------------------------------------------
# Accounts from before the change
# ------------------------------------------------------------------
def test_existing_account_with_a_verified_phone_signs_in_directly(client, captured):
    phone = _unique_phone()
    email = _legacy_user(phone=phone, phone_verified=True)
    response = _login_via_api(client, captured, phone)
    assert response.status_code == 200
    assert client.get(f"{A}/me", headers=_bearer(response.json()["data"])).json()["data"]["email"] == email


def _recover(client, captured, email: str, phone: str) -> httpx.Response:
    assert client.post(f"{A}/recovery/request", json={"email": email}).status_code == 200
    verified = client.post(
        f"{A}/recovery/verify", json={"email": email, "code": _wait_for(captured["email"], email)}
    )
    assert verified.status_code == 200, verified.text
    token = verified.json()["data"]["recovery_token"]
    assert client.post(
        f"{A}/recovery/phone/request", json={"recovery_token": token, "phone": phone}
    ).status_code == 200
    return client.post(
        f"{A}/recovery/phone/verify", json={"recovery_token": token, "code": _wait_for(captured["phone"], phone)}
    )


def test_existing_account_without_a_phone_recovers_by_email_and_keeps_its_data(client, captured):
    email, phone = _legacy_user(), _unique_phone()
    user_id = str(_sql("SELECT id FROM auth.users WHERE email = :e", e=email))

    response = _recover(client, captured, email, phone)
    assert response.status_code == 200
    me = client.get(f"{A}/me", headers=_bearer(response.json()["data"])).json()["data"]
    assert me["id"] == user_id and me["phone"] == phone and me["phone_verified"] is True
    assert any(n["to"] == email and "recovered" in n["message"] for n in captured["notices"])
    # The password column is left alone.
    assert _sql("SELECT password_hash FROM auth.users WHERE email = :e", e=email) == "$argon2id$leftover"
    # From now on, the number signs in.
    assert _login_via_api(client, captured, phone).status_code == 200


def test_recovery_signs_out_every_other_device_and_retires_the_old_number(client, captured):
    tokens, email, old_phone = _register_full_via_api(client, captured)
    captured["email"].clear(), captured["phone"].clear()

    assert _recover(client, captured, email, _unique_phone()).status_code == 200

    assert client.post(f"{A}/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 401
    client.post(f"{A}/login/otp/request", json={"phone": old_phone})
    time.sleep(0.2)
    assert old_phone not in captured["phone"]


def test_recovery_does_not_reveal_whether_an_email_has_an_account(client, captured):
    known, unknown = _legacy_user(), _unique_email()
    transcripts = []
    for email in (known, unknown):
        steps = [client.post(f"{A}/recovery/request", json={"email": email})]
        steps += [client.post(f"{A}/recovery/verify", json={"email": email, "code": "x"}) for _ in range(6)]
        transcripts.append([(r.status_code, r.json()["message"]) for r in steps])
    assert transcripts[0] == transcripts[1]
    assert unknown not in captured["email"]


def test_recovery_token_is_required_single_use_and_cannot_take_over_a_number(client, captured):
    _, _, taken = _register_full_via_api(client, captured)
    captured["phone"].clear()
    email = _legacy_user()
    assert client.post(
        f"{A}/recovery/phone/request", json={"recovery_token": "made-up", "phone": _unique_phone()}
    ).status_code == 401

    client.post(f"{A}/recovery/request", json={"email": email})
    token = client.post(
        f"{A}/recovery/verify", json={"email": email, "code": _wait_for(captured["email"], email)}
    ).json()["data"]["recovery_token"]

    # A number that belongs to someone else: refused, only after proving it.
    client.post(f"{A}/recovery/phone/request", json={"recovery_token": token, "phone": taken})
    conflict = client.post(
        f"{A}/recovery/phone/verify", json={"recovery_token": token, "code": _wait_for(captured["phone"], taken)}
    )
    assert conflict.status_code == 409
    assert conflict.json()["errors"][0]["code"] == "IDENTIFIER_IN_USE"

    # The user can carry on with another number; then the token is spent.
    phone = _unique_phone()
    client.post(f"{A}/recovery/phone/request", json={"recovery_token": token, "phone": phone})
    body = {"recovery_token": token, "code": _wait_for(captured["phone"], phone)}
    assert client.post(f"{A}/recovery/phone/verify", json=body).status_code == 200
    again = client.post(f"{A}/recovery/phone/verify", json=body)
    assert again.status_code == 401
    assert again.json()["errors"][0]["code"] == "RECOVERY_SESSION_INVALID"


# ------------------------------------------------------------------
# Step-up for sensitive actions
# ------------------------------------------------------------------
@pytest.mark.parametrize(
    ("path", "field", "new_value"),
    [("/phone/change/start", "new_phone", _unique_phone), ("/email/change/start", "new_email", _unique_email)],
)
def test_changing_a_credential_on_an_old_session_needs_a_code(client, captured, path, field, new_value):
    tokens, _, phone = _register_full_via_api(client, captured)
    captured["phone"].clear()
    _age_session(tokens)
    body = {field: new_value()}

    refused = client.post(f"{A}{path}", json=body, headers=_bearer(tokens))
    assert refused.status_code == 403
    assert refused.json()["errors"][0]["code"] == "REAUTHENTICATION_REQUIRED"

    step_up = client.post(f"{A}/step-up/request", headers=_bearer(tokens))
    assert step_up.status_code == 200
    assert step_up.json()["data"]["channel"] == "phone"
    assert phone not in step_up.text
    code = _wait_for(captured["phone"], phone)

    wrong = client.post(f"{A}{path}", json={**body, "otp_code": "x"}, headers=_bearer(tokens))
    assert wrong.status_code == 403  # not 401, which would make clients refresh and retry
    assert wrong.json()["errors"][0]["code"] == "OTP_INVALID"
    ok = client.post(f"{A}{path}", json={**body, "otp_code": code}, headers=_bearer(tokens))
    assert ok.status_code == 200
    reused = client.post(f"{A}{path}", json={**body, "otp_code": code}, headers=_bearer(tokens))
    assert reused.status_code == 403


def test_refreshing_does_not_count_as_a_recent_sign_in(client, captured):
    tokens, _, _ = _register_full_via_api(client, captured)
    _age_session(tokens)
    tokens = client.post(f"{A}/refresh", json={"refresh_token": tokens["refresh_token"]}).json()["data"]
    response = client.post(f"{A}/phone/change/start", json={"new_phone": _unique_phone()}, headers=_bearer(tokens))
    assert response.status_code == 403


# ------------------------------------------------------------------
# Parallel requests, through the app
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_parallel_wrong_codes_cannot_exceed_the_attempt_limit():
    """SEC-05. A burst of wrong codes gets `OTP_MAX_ATTEMPTS` answers in
    total; every other request is refused without its code being compared."""
    from app.core.rabbitmq import rabbitmq_client
    from app.core.redis import redis_client
    from app.db.session import database

    phone = _unique_phone()
    transport = httpx.ASGITransport(app=app, client=("198.51.100.7", 1))
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            assert (await http.post(f"{A}/login/otp/request", json={"phone": phone})).status_code == 200
            responses = await asyncio.gather(
                *(http.post(f"{A}/login/otp/verify", json={"phone": phone, "code": f"w{i}"}) for i in range(25))
            )
    finally:
        await redis_client.close()
        await rabbitmq_client.close()
        await database.dispose()
    codes = [r.json()["errors"][0]["code"] for r in responses]
    assert codes.count("OTP_INVALID") == settings.otp_max_attempts
    assert codes.count("OTP_ATTEMPTS_EXCEEDED") == 25 - settings.otp_max_attempts

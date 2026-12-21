"""Unified sign-in and automatic registration (docs/auth/UNIFIED_AUTH.md),
through the real app and real Postgres/Redis. Only the SMS/email boundary and
the Google/Apple servers are faked.
"""

import asyncio
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
import respx

from app.core.config import get_settings
from app.services.auth_service import PLACEHOLDER_NAME
from app.services.google_oauth_client import GoogleOAuthClient, GoogleProfile
from app.services.sms_sender import SmsSender
from sendlo_shared.event_bus import EventPublisher
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.security import decode_token
from tests.apple_test_utils import mock_apple, unique_sub
from tests.test_apple_auth_api import _callback_body, apple_enabled  # noqa: F401 - fixture
from tests.test_auth_api import _login_via_api, _register_full_via_api, _unique_email, _unique_phone
from tests.test_otp_only_auth import (  # noqa: F401 - fixtures
    _age_session,
    _bearer,
    _legacy_user,
    _recover,
    _sql,
    _wait_for,
    captured,
    client,
    redis_sync,
)

settings = get_settings()
A = "/api/v1/auth"


@pytest.fixture
def events(monkeypatch):
    published = []

    async def fake_publish(self, event, *args, **kwargs):
        published.append(event)

    monkeypatch.setattr(EventPublisher, "publish", fake_publish)
    return published


def _start(client, phone):
    return client.post(f"{A}/phone/start", json={"phone": phone})


def _verify(client, phone, code):
    return client.post(f"{A}/phone/verify", json={"phone": phone, "code": code})


def _continue_with_phone(client, captured, redis_sync, phone):
    """Start and verify; the previous code's cooldown and the per-minute IP
    limits are lifted so a test can sign in several times."""
    redis_sync.delete(f"otp:cooldown:login_phone:{phone}")
    for key in redis_sync.scan_iter("ratelimit:auth-*"):
        redis_sync.delete(key)
    captured["phone"].pop(phone, None)
    assert _start(client, phone).status_code == 200
    return _verify(client, phone, _wait_for(captured["phone"], phone))


def _tokens(response) -> dict:
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _me(client, tokens) -> dict:
    response = client.get(f"{A}/me", headers=_bearer(tokens))
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _error(response) -> str:
    return response.json()["errors"][0]["code"]


def _accounts(phone=None, email=None) -> int:
    return _sql("SELECT count(*) FROM auth.users WHERE phone = :p OR lower(email) = lower(:e)", p=phone, e=email)


def _add_email(client, captured, tokens, email, **extra):
    started = client.post(
        f"{A}/email/change/start", json={"new_email": email, **extra}, headers=_bearer(tokens)
    )
    if started.status_code != 200:
        return started
    return client.post(
        f"{A}/email/change/verify", json={"code": _wait_for(captured["email"], email)}, headers=_bearer(tokens)
    )


def _fake_google(monkeypatch, *, sub, email, email_verified=True, name="Ada"):
    async def exchange(self, *, code, redirect_uri=None, code_verifier=None):
        return GoogleProfile(sub=sub, email=email, email_verified=email_verified, name=name)

    monkeypatch.setattr(GoogleOAuthClient, "exchange_code", exchange)


def _google(client):
    return client.post(f"{A}/google/callback", json={"code": "x"})


# ------------------------------------------------------------------
# Phone: new and existing numbers
# ------------------------------------------------------------------
def test_new_number_gets_an_account_a_session_and_onboarding(client, captured, redis_sync, events):
    phone = _unique_phone()
    tokens = _tokens(_continue_with_phone(client, captured, redis_sync, phone))

    assert set(tokens) == {"access_token", "refresh_token", "token_type", "expires_in"}
    me = _me(client, tokens)
    assert me["phone"] == phone and me["phone_verified"] is True
    assert me["email"] is None and me["email_verified"] is False
    assert me["name"] == PLACEHOLDER_NAME
    assert me["onboarding_required"] is True

    registered = [e for e in events if e.event_name == "user.registered"]
    assert [(e.user_id, e.email, e.phone) for e in registered] == [(me["id"], None, phone)]
    capability = [e for e in events if e.event_name == "capability.changed"][-1]
    assert (capability.email_verified, capability.phone_verified, capability.has_credential) == (False, True, True)


def test_existing_number_signs_in_to_the_same_account(client, captured, redis_sync, events):
    _, email, phone = _register_full_via_api(client, captured)
    user_id = str(_sql("SELECT id FROM auth.users WHERE phone = :p", p=phone))
    events.clear()

    me = _me(client, _tokens(_continue_with_phone(client, captured, redis_sync, phone)))

    assert me["id"] == user_id and me["email"] == email and me["onboarding_required"] is False
    assert not [e for e in events if e.event_name == "user.registered"]


def test_signing_in_again_never_creates_a_second_account(client, captured, redis_sync):
    phone = _unique_phone()
    spellings = [phone, phone.removeprefix("+91"), f"0{phone.removeprefix('+91')}"]
    ids = set()
    for spelling in spellings:
        redis_sync.delete(f"otp:cooldown:login_phone:{phone}")
        assert _start(client, spelling).status_code == 200
        ids.add(_me(client, _tokens(_verify(client, spelling, _wait_for(captured["phone"], phone))))["id"])
    assert len(ids) == 1 and _accounts(phone) == 1


def test_session_refresh_and_logout_work_for_an_account_without_an_email(client, captured, redis_sync):
    tokens = _tokens(_continue_with_phone(client, captured, redis_sync, _unique_phone()))
    refreshed = _tokens(client.post(f"{A}/refresh", json={"refresh_token": tokens["refresh_token"]}))
    assert _me(client, refreshed)["onboarding_required"] is True
    assert client.post(f"{A}/logout", headers=_bearer(refreshed)).status_code == 200
    assert client.post(f"{A}/refresh", json={"refresh_token": refreshed["refresh_token"]}).status_code == 401


def test_onboarding_adds_name_and_email_and_then_everything_else_works(client, captured, redis_sync):
    phone, email = _unique_phone(), _unique_email()
    tokens = _tokens(_continue_with_phone(client, captured, redis_sync, phone))
    assert client.patch(f"{A}/me", json={"name": "Ada"}, headers=_bearer(tokens)).status_code == 200
    assert _add_email(client, captured, tokens, email).status_code == 200

    me = _me(client, tokens)
    assert (me["name"], me["email"], me["email_verified"], me["onboarding_required"]) == ("Ada", email, True, False)
    # The email is a working recovery credential.
    assert _me(client, _tokens(_recover(client, captured, email, _unique_phone())))["id"] == me["id"]


def test_onboarding_resumed_later_asks_for_a_step_up_code(client, captured, redis_sync):
    phone, email = _unique_phone(), _unique_email()
    tokens = _tokens(_continue_with_phone(client, captured, redis_sync, phone))
    _age_session(tokens)

    refused = _add_email(client, captured, tokens, email)
    assert refused.status_code == 403 and _error(refused) == "REAUTHENTICATION_REQUIRED"

    sent = client.post(f"{A}/step-up/request", headers=_bearer(tokens))
    assert sent.json()["data"]["channel"] == "phone"
    code = _wait_for(captured["phone"], phone)
    assert _add_email(client, captured, tokens, email, otp_code=code).status_code == 200


# ------------------------------------------------------------------
# Phone: refusals
# ------------------------------------------------------------------
@pytest.mark.parametrize("change", ["is_active = false", "deleted_at = now()", "deletion_requested_at = now()"])
def test_restricted_accounts_are_refused_and_not_replaced(client, captured, redis_sync, change):
    _, _, phone = _register_full_via_api(client, captured)
    _sql(f"UPDATE auth.users SET {change} WHERE phone = :p", p=phone)
    sessions = _sql("SELECT count(*) FROM auth.sessions s JOIN auth.users u ON u.id = s.user_id WHERE u.phone = :p", p=phone)

    response = _continue_with_phone(client, captured, redis_sync, phone)

    assert response.status_code == 401 and response.json()["message"] == "Invalid credentials"
    assert response.json()["data"] is None
    assert _accounts(phone) == 1
    assert sessions == _sql(
        "SELECT count(*) FROM auth.sessions s JOIN auth.users u ON u.id = s.user_id WHERE u.phone = :p", p=phone
    )


def test_a_number_the_account_never_verified_does_not_sign_in(client, captured, redis_sync):
    phone = _unique_phone()
    email = _legacy_user(phone=phone, phone_verified=False)

    response = _continue_with_phone(client, captured, redis_sync, phone)
    assert response.status_code == 409 and _error(response) == "ACCOUNT_EXISTS"
    assert email not in response.text
    assert _accounts(phone) == 1

    # The way in is the account's email.
    me = _me(client, _tokens(_recover(client, captured, email, phone)))
    assert me["email"] == email and me["phone_verified"] is True


def test_start_answers_the_same_for_every_kind_of_number(client, captured, redis_sync):
    _, _, known = _register_full_via_api(client, captured)
    _, _, suspended = _register_full_via_api(client, captured)
    _sql("UPDATE auth.users SET is_active = false WHERE phone = :p", p=suspended)
    unverified = _unique_phone()
    _legacy_user(phone=unverified, phone_verified=False)
    captured["phone"].clear()

    transcripts = []
    numbers = [known, suspended, unverified, _unique_phone()]
    for phone in numbers:
        for key in redis_sync.scan_iter("ratelimit:auth-*"):
            redis_sync.delete(key)
        steps = [_start(client, phone), _start(client, phone)]
        steps += [_verify(client, phone, "x") for _ in range(6)]
        transcripts.append([(r.status_code, r.json()["message"], r.json().get("errors")) for r in steps])

    assert [status for status, _, _ in transcripts[0]] == [200, 429, 401, 401, 401, 401, 401, 429]
    assert all(t == transcripts[0] for t in transcripts)
    assert set(numbers) <= set(captured["phone"])  # everyone really gets a code


@pytest.mark.parametrize("phone", ["", "12345", "+14155550123", "+912240001234"])
def test_only_indian_mobile_numbers_are_accepted(client, captured, phone):
    assert _start(client, phone).status_code == 422
    assert _verify(client, phone, "123456").status_code == 422
    assert captured["phone"] == {}


# ------------------------------------------------------------------
# Phone: code security
# ------------------------------------------------------------------
def test_wrong_reused_and_expired_codes_create_nothing(client, captured, redis_sync):
    phone = _unique_phone()
    _start(client, phone)
    code = _wait_for(captured["phone"], phone)
    wrong = _verify(client, phone, "000000" if code != "000000" else "111111")
    assert wrong.status_code == 401 and _error(wrong) == "OTP_INVALID"
    redis_sync.pexpire(f"otp:v2:login_phone:{phone}", 1)
    time.sleep(0.05)
    expired = _verify(client, phone, code)
    assert expired.status_code == 401 and _error(expired) == "OTP_EXPIRED"
    assert _accounts(phone) == 0

    redis_sync.delete(f"otp:cooldown:login_phone:{phone}")
    _start(client, phone)
    code = _wait_for(captured["phone"], phone)
    assert _verify(client, phone, code).status_code == 200
    assert _error(_verify(client, phone, code)) == "OTP_EXPIRED"


def test_attempts_are_limited(client, captured):
    phone = _unique_phone()
    _start(client, phone)
    code = _wait_for(captured["phone"], phone)
    for _ in range(settings.otp_max_attempts):
        assert _error(_verify(client, phone, "x")) == "OTP_INVALID"
    locked = _verify(client, phone, code)
    assert locked.status_code == 429 and _error(locked) == "OTP_ATTEMPTS_EXCEEDED"
    assert _accounts(phone) == 0


def test_limits_are_shared_with_the_older_sign_in_route(client, captured, redis_sync):
    """Two routes must not mean twice the messages."""
    phone = _unique_phone()
    assert _start(client, phone).status_code == 200
    cooldown = client.post(f"{A}/login/otp/request", json={"phone": phone})
    assert cooldown.status_code == 429 and _error(cooldown) == "OTP_COOLDOWN"

    routes = [f"{A}/login/otp/request", f"{A}/phone/start"]
    for i in range(settings.otp_max_per_day_per_identifier - 1):
        for key in [f"otp:cooldown:login_phone:{phone}", *redis_sync.scan_iter("ratelimit:auth-*")]:
            redis_sync.delete(key)
        assert client.post(routes[i % 2], json={"phone": phone}).status_code == 200
    redis_sync.delete(f"otp:cooldown:login_phone:{phone}")
    daily = _start(client, phone)
    assert daily.status_code == 429 and _error(daily) == "OTP_DAILY_LIMIT"


def test_per_address_limits_apply(client, redis_sync):
    statuses = [_start(client, _unique_phone()).status_code for _ in range(12)]
    assert statuses == [200] * 10 + [429] * 2
    phone = _unique_phone()
    assert [_verify(client, phone, "x").status_code for _ in range(32)][-2:] == [429, 429]


def test_a_code_for_another_purpose_cannot_create_an_account(client, captured):
    phone = _unique_phone()
    client.post(f"{A}/register/start", json={"name": "X", "phone": phone})
    assert _error(_verify(client, phone, _wait_for(captured["phone"], phone))) == "OTP_EXPIRED"
    assert _accounts(phone) == 0


def test_a_failed_send_is_reported_and_can_be_retried(client, captured, monkeypatch):
    async def fail(self, *, phone, code):
        raise ExternalServiceException("SMS provider unavailable")

    phone = _unique_phone()
    with monkeypatch.context() as patch:
        patch.setattr(SmsSender, "send_otp_sms", fail)
        assert _start(client, phone).status_code == 502
    assert _start(client, phone).status_code == 200


def test_parallel_verifies_create_one_account_and_one_session(client, captured):
    phone = _unique_phone()
    _start(client, phone)
    code = _wait_for(captured["phone"], phone)
    with ThreadPoolExecutor(8) as pool:
        statuses = [r.status_code for r in pool.map(lambda _: _verify(client, phone, code), range(8))]
    assert statuses.count(200) == 1 and _accounts(phone) == 1


@pytest.mark.asyncio
async def test_losing_the_race_to_create_a_number_signs_in_to_the_winner(db_session):
    """The unique index decides; the loser uses the account that won."""
    from unittest.mock import AsyncMock

    from app.core.redis import redis_client
    from app.repositories.user_repository import UserRepository
    from tests.test_auth_service import _make_service

    users = UserRepository(db_session)
    phone = _unique_phone()
    winner = await users.create_verified_user(name="Winner", email=None, phone=phone)
    service, _, _ = _make_service(db_session, redis_client)
    service._events = AsyncMock()

    assert (await service._create_phone_user(phone)).id == winner.id
    service._events.publish.assert_not_awaited()


# ------------------------------------------------------------------
# Someone who already had an account
# ------------------------------------------------------------------
def test_an_old_account_can_take_the_number_from_an_unfinished_sign_up(client, captured, redis_sync):
    email, phone = _legacy_user(), _unique_phone()
    old_id = str(_sql("SELECT id FROM auth.users WHERE email = :e", e=email))
    new = _tokens(_continue_with_phone(client, captured, redis_sync, phone))
    new_id = _me(client, new)["id"]

    # Onboarding finds out, only after the email's code: nothing is merged.
    taken = _add_email(client, captured, new, email)
    assert taken.status_code == 409 and _error(taken) == "IDENTIFIER_IN_USE"
    assert _me(client, new)["email"] is None

    recovered = _tokens(_recover(client, captured, email, phone))
    me = _me(client, recovered)
    assert me["id"] == old_id and me["phone"] == phone
    # The unfinished account is closed and signed out, not erased.
    assert _sql("SELECT phone IS NULL AND deleted_at IS NOT NULL FROM auth.users WHERE id = :i", i=uuid.UUID(new_id))
    assert client.post(f"{A}/refresh", json={"refresh_token": new["refresh_token"]}).status_code == 401
    assert client.get(f"{A}/me", headers=_bearer(new)).status_code == 401
    assert _me(client, _tokens(_continue_with_phone(client, captured, redis_sync, phone)))["id"] == old_id


@pytest.mark.parametrize(
    "change",
    [
        "email = 'kept-' || id || '@example.com', email_verified_at = now()",
        "google_id = 'g-' || id",
        "is_active = false",
        "deletion_requested_at = now()",
        "deleted_at = now()",
        "created_at = now() - interval '25 hours'",
    ],
)
def test_a_number_is_never_taken_from_any_other_account(client, captured, redis_sync, change):
    email, phone = _legacy_user(), _unique_phone()
    owner = _me(client, _tokens(_continue_with_phone(client, captured, redis_sync, phone)))["id"]
    _sql(f"UPDATE auth.users SET {change} WHERE id = :i", i=uuid.UUID(owner))
    captured["phone"].clear()

    response = _recover(client, captured, email, phone)

    assert response.status_code == 409 and _error(response) == "IDENTIFIER_IN_USE"
    assert str(_sql("SELECT id FROM auth.users WHERE phone = :p", p=phone)) == owner


# ------------------------------------------------------------------
# Google
# ------------------------------------------------------------------
def test_google_creates_once_and_then_signs_in(client, captured, monkeypatch):
    sub, email = f"g-{uuid.uuid4().hex}", _unique_email()
    _fake_google(monkeypatch, sub=sub, email=email)
    first = _me(client, _tokens(_google(client)))
    assert first["google_linked"] is True and first["onboarding_required"] is False

    # Google's subject decides, not the email, which can change.
    _fake_google(monkeypatch, sub=sub, email=_unique_email())
    assert _me(client, _tokens(_google(client)))["id"] == first["id"]
    assert _accounts(email=email) == 1


def test_google_joins_a_phone_account_only_through_a_verified_email(client, captured, redis_sync, monkeypatch):
    phone, email = _unique_phone(), _unique_email()
    tokens = _tokens(_continue_with_phone(client, captured, redis_sync, phone))
    assert _add_email(client, captured, tokens, email).status_code == 200
    user_id = _me(client, tokens)["id"]

    _fake_google(monkeypatch, sub=f"g-{uuid.uuid4().hex}", email=email, email_verified=False)
    assert _google(client).status_code == 401
    assert _me(client, tokens)["google_linked"] is False

    _fake_google(monkeypatch, sub=f"g-{uuid.uuid4().hex}", email=email)
    assert _me(client, _tokens(_google(client)))["id"] == user_id
    assert _accounts(email=email) == 1


@pytest.mark.parametrize("change", ["is_active = false", "deleted_at = now()", "deletion_requested_at = now()"])
def test_google_refuses_restricted_accounts(client, captured, monkeypatch, change):
    email = _unique_email()
    _fake_google(monkeypatch, sub=f"g-{uuid.uuid4().hex}", email=email)
    _tokens(_google(client))
    _sql(f"UPDATE auth.users SET {change} WHERE email = :e", e=email)
    assert _google(client).status_code == 401
    assert _accounts(email=email) == 1


def test_a_number_held_by_a_google_account_signs_in_to_it(client, captured, redis_sync, monkeypatch):
    phone = _unique_phone()
    _fake_google(monkeypatch, sub=f"g-{uuid.uuid4().hex}", email=_unique_email())
    tokens = _tokens(_google(client))
    assert client.post(f"{A}/phone/change/start", json={"new_phone": phone}, headers=_bearer(tokens)).status_code == 200
    code = _wait_for(captured["phone"], phone)
    assert client.post(f"{A}/phone/change/verify", json={"code": code}, headers=_bearer(tokens)).status_code == 200

    me = _me(client, _tokens(_continue_with_phone(client, captured, redis_sync, phone)))
    assert me["id"] == _me(client, tokens)["id"] and me["google_linked"] is True


# ------------------------------------------------------------------
# Apple
# ------------------------------------------------------------------
@respx.mock
def test_apple_creates_once_and_then_signs_in(client, captured, apple_enabled):  # noqa: F811
    sub, email = unique_sub(), _unique_email()
    mock_apple(respx.mock, sub=sub)
    first = _me(client, _tokens(client.post(f"{A}/apple/callback", json=_callback_body(sub, email=email))))
    again = _me(client, _tokens(client.post(f"{A}/apple/callback", json=_callback_body(sub, full_name=None))))
    assert first["id"] == again["id"] and again["email"] == email and again["name"] == "Ada Lovelace"
    assert first["apple_linked"] is True and first["onboarding_required"] is False
    assert _accounts(email=email) == 1


@respx.mock
def test_apple_never_merges_into_a_phone_account_by_email(client, captured, redis_sync, apple_enabled):  # noqa: F811
    sub, email = unique_sub(), _unique_email()
    mock_apple(respx.mock, sub=sub)
    tokens = _tokens(_continue_with_phone(client, captured, redis_sync, _unique_phone()))
    assert _add_email(client, captured, tokens, email).status_code == 200

    response = client.post(f"{A}/apple/callback", json=_callback_body(sub, email=email))
    assert response.status_code == 409 and _error(response) == "ACCOUNT_LINK_REQUIRED"
    assert _me(client, tokens)["apple_linked"] is False

    # The way to link: signed in, from the account itself.
    body = _callback_body(sub, email=email)
    link = {k: body[k] for k in ("identity_token", "authorization_code", "raw_nonce")}
    assert client.post(f"{A}/apple/link", json=link, headers=_bearer(tokens)).status_code == 200
    signed_in = client.post(f"{A}/apple/callback", json=_callback_body(sub, email=email))
    assert _me(client, _tokens(signed_in))["id"] == _me(client, tokens)["id"]


# ------------------------------------------------------------------
# Account deletion and released clients
# ------------------------------------------------------------------
def test_an_account_without_an_email_reaches_deletion_through_its_number(client, captured, redis_sync):
    phone = _unique_phone()
    tokens = _tokens(_continue_with_phone(client, captured, redis_sync, phone))
    from app.models.user import User
    from app.services.account_deletion_service import AccountDeletionService
    from sendlo_shared.exceptions import UnauthorizedException

    verified = User(phone=phone, phone_verified_at=_sql("SELECT now()"), email=None)
    assert AccountDeletionService._reverification_target(verified) == ("deletion_phone", phone)
    with pytest.raises(UnauthorizedException):
        AccountDeletionService._reverification_target(User(phone=None, email=None))
    assert _me(client, tokens)["phone"] == phone


def test_released_clients_keep_working(client, captured, redis_sync):
    """The older routes are unchanged, and both reach the same account."""
    _, email, phone = _register_full_via_api(client, captured)
    old = _me(client, _tokens(_login_via_api(client, captured, phone)))
    new = _me(client, _tokens(_continue_with_phone(client, captured, redis_sync, phone)))
    assert old["id"] == new["id"] and old["email"] == email

    unknown = _unique_phone()
    assert client.post(f"{A}/login/otp/request", json={"phone": unknown}).status_code == 200
    time.sleep(0.2)
    assert unknown not in captured["phone"]  # still sends nothing, creates nothing
    assert _accounts(unknown) == 0

    # An account made by the new app signs in from an old one.
    fresh = _unique_phone()
    created = _me(client, _tokens(_continue_with_phone(client, captured, redis_sync, fresh)))
    assert _me(client, _tokens(_login_via_api(client, captured, fresh)))["id"] == created["id"]


def test_token_claims_are_unchanged(client, captured, redis_sync):
    tokens = _tokens(_continue_with_phone(client, captured, redis_sync, _unique_phone()))
    claims = decode_token(
        tokens["access_token"], secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )
    assert claims.type == "access" and claims.sub and claims.sid

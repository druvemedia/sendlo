"""Store review sign-in (Apple App Review / Google Play), through the real
app, Postgres and Redis. Only the SMS/email boundary is faked.

The fixed code here is a test value. The real one lives only in the
production environment and must never appear in this repository.
"""

import asyncio
import io
import json
import logging
import time
import uuid

import pytest
import redis as sync_redis
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.api import deps
from app.core.config import Settings, get_settings
from app.main import app
from app.scripts import provision_store_review_account as provisioning
from app.services.email_sender import EmailSender
from app.services.otp_service import OtpService
from app.services.sms_sender import SmsSender
from app.services.store_review import STORE_REVIEW_PHONE
from sendlo_shared.logging import configure_logging
from sendlo_shared.security import decode_token
from tests.test_auth_api import _register_full_via_api, _unique_email, _unique_phone

settings = get_settings()
A = "/api/v1/auth"
FIXED = "246802"
REVIEW_DIGITS = STORE_REVIEW_PHONE.removeprefix("+91")
CODE_KEY = f"otp:v2:login_phone:{STORE_REVIEW_PHONE}"
COOLDOWN_KEY = f"otp:cooldown:login_phone:{STORE_REVIEW_PHONE}"


# ------------------------------------------------------------------
# Fixtures and helpers
# ------------------------------------------------------------------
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


def _remove_review_number_holders() -> None:
    _sql("DELETE FROM auth.users WHERE phone = :p", p=STORE_REVIEW_PHONE)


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


@pytest.fixture(autouse=True)
def clean_review_number():
    _remove_review_number_holders()
    yield
    _remove_review_number_holders()


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def _create_user(*, phone: str, active=True, phone_verified=True, deleted=False, deletion_requested=False) -> uuid.UUID:
    user_id = uuid.uuid4()
    _sql(
        "INSERT INTO auth.users (id, name, email, phone, is_active, email_verified_at, phone_verified_at, "
        "deleted_at, deletion_requested_at) VALUES (:id, 'Store Review', :e, :p, :a, now(), "
        "CASE WHEN :v THEN now() END, CASE WHEN :d THEN now() END, CASE WHEN :r THEN now() END)",
        id=user_id, e=_unique_email(), p=phone, a=active, v=phone_verified, d=deleted, r=deletion_requested,
    )
    return user_id


@pytest.fixture
def review_on(monkeypatch):
    """Flag on, pointing at the given account id."""

    def enable(user_id: uuid.UUID | str, *, max_failures: int = 10) -> None:
        monkeypatch.setattr(deps.settings, "store_review_demo_enabled", True)
        monkeypatch.setattr(deps.settings, "store_review_demo_user_id", str(user_id))
        monkeypatch.setattr(deps.settings, "store_review_demo_otp", FIXED)
        monkeypatch.setattr(deps.settings, "store_review_demo_max_failures_per_day", max_failures)

    return enable


def _request(client, phone=STORE_REVIEW_PHONE, redis_client=None):
    if redis_client is not None:
        redis_client.delete(f"otp:cooldown:login_phone:{phone}")
    return client.post(f"{A}/login/otp/request", json={"phone": phone})


def _verify(client, code, phone=STORE_REVIEW_PHONE):
    return client.post(f"{A}/login/otp/verify", json={"phone": phone, "code": code})


def _error_code(response) -> str | None:
    errors = response.json().get("errors") or []
    return errors[0].get("code") if errors else None


def _settle(captured) -> None:
    """Background SMS deliveries run on the app's loop: give them a moment,
    so 'nothing was sent' is not just 'not sent yet'."""
    time.sleep(0.3)


# ------------------------------------------------------------------
# The review sign-in itself
# ------------------------------------------------------------------
def test_review_number_and_fixed_code_sign_in_with_an_ordinary_session(client, captured, review_on):
    user_id = _create_user(phone=STORE_REVIEW_PHONE)
    review_on(user_id)

    assert _request(client).status_code == 200
    response = _verify(client, FIXED)

    assert response.status_code == 200
    tokens = response.json()["data"]
    claims = decode_token(
        tokens["access_token"], secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )
    assert claims.sub == str(user_id)
    raw = json.loads(__import__("base64").urlsafe_b64decode(tokens["access_token"].split(".")[1] + "=="))
    # Exactly the claims every creator gets: no role, scope or admin marker.
    assert set(raw) == {"sub", "type", "iat", "exp", "jti", "sid", "iss", "aud"}
    _settle(captured)
    assert captured["phone"] == {}  # no SMS for the review number
    me = client.get(f"{A}/me", headers={"Authorization": f"Bearer {tokens['access_token']}"})
    assert me.status_code == 200 and me.json()["data"]["id"] == str(user_id)
    assert _sql("SELECT login_method FROM auth.sessions WHERE user_id = :u", u=user_id) == "PHONE_OTP"


@pytest.mark.parametrize("typed", ["+91 81697 70297", "8169770297", "+918169770297"])
def test_any_spelling_of_the_number_is_the_same_number(client, review_on, typed):
    review_on(_create_user(phone=STORE_REVIEW_PHONE))
    assert _request(client, phone=typed).status_code == 200
    assert _verify(client, FIXED, phone=typed).status_code == 200


def test_wrong_code_is_rejected_and_counts_as_an_attempt(client, review_on):
    review_on(_create_user(phone=STORE_REVIEW_PHONE))
    _request(client)
    wrong = _verify(client, "000000")
    assert wrong.status_code == 401 and _error_code(wrong) == "OTP_INVALID"
    assert sync_redis.Redis.from_url(settings.redis_url).hget(CODE_KEY, "attempts") == b"1"
    assert _verify(client, FIXED).status_code == 200


def test_fixed_code_needs_a_sign_in_request_first(client, review_on):
    review_on(_create_user(phone=STORE_REVIEW_PHONE))
    response = _verify(client, FIXED)
    assert response.status_code == 401 and _error_code(response) == "OTP_EXPIRED"


def test_fixed_code_is_single_use_per_request(client, review_on):
    review_on(_create_user(phone=STORE_REVIEW_PHONE))
    _request(client)
    assert _verify(client, FIXED).status_code == 200
    replay = _verify(client, FIXED)
    assert replay.status_code == 401 and _error_code(replay) == "OTP_EXPIRED"


def test_expired_code_is_rejected(client, review_on, redis_sync):
    review_on(_create_user(phone=STORE_REVIEW_PHONE))
    _request(client)
    assert 0 < redis_sync.ttl(CODE_KEY) <= settings.otp_expire_seconds
    redis_sync.delete(CODE_KEY)  # what the TTL does after OTP_EXPIRE_SECONDS
    response = _verify(client, FIXED)
    assert response.status_code == 401 and _error_code(response) == "OTP_EXPIRED"


# ------------------------------------------------------------------
# Never a universal code
# ------------------------------------------------------------------
def test_other_number_with_fixed_code_is_rejected(client, captured, review_on):
    review_on(_create_user(phone=STORE_REVIEW_PHONE))
    _, _, other_phone = _register_full_via_api(client, captured)
    captured["phone"].clear()

    assert _request(client, phone=other_phone, redis_client=sync_redis.Redis.from_url(settings.redis_url)).status_code == 200
    deadline = time.monotonic() + 5
    while other_phone not in captured["phone"] and time.monotonic() < deadline:
        time.sleep(0.01)
    real_code = captured["phone"][other_phone]  # the ordinary MSG91 path still sends
    if real_code == FIXED:
        pytest.skip("random code happened to equal the test code (1 in a million)")
    response = _verify(client, FIXED, phone=other_phone)
    assert response.status_code == 401 and _error_code(response) == "OTP_INVALID"
    assert _verify(client, real_code, phone=other_phone).status_code == 200


def test_unknown_number_with_fixed_code_is_rejected(client, captured, review_on):
    review_on(_create_user(phone=STORE_REVIEW_PHONE))
    unknown = _unique_phone()
    assert _request(client, phone=unknown).status_code == 200
    response = _verify(client, FIXED, phone=unknown)
    assert response.status_code == 401 and _error_code(response) == "OTP_INVALID"
    _settle(captured)
    assert captured["phone"] == {}


def test_number_held_by_a_different_account_never_gets_the_fixed_code(client, captured, review_on):
    """Flag on, but the configured id is not the account holding the number
    (e.g. the number was recycled to a real customer)."""
    customer = _create_user(phone=STORE_REVIEW_PHONE)
    review_on(uuid.uuid4())

    assert _request(client).status_code == 200
    deadline = time.monotonic() + 5
    while STORE_REVIEW_PHONE not in captured["phone"] and time.monotonic() < deadline:
        time.sleep(0.01)
    sms_code = captured["phone"][STORE_REVIEW_PHONE]  # ordinary flow: a real SMS
    if sms_code == FIXED:
        pytest.skip("random code happened to equal the test code (1 in a million)")
    assert _error_code(_verify(client, FIXED)) == "OTP_INVALID"
    tokens = _verify(client, sms_code).json()["data"]
    assert decode_token(
        tokens["access_token"], secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    ).sub == str(customer)


def test_misconfigured_id_pointing_at_a_customer_never_opens_their_account(client, captured, review_on):
    """STORE_REVIEW_DEMO_USER_ID set to an ordinary customer's id by mistake:
    their number is not the review number, so the fixed code still fails."""
    customer = _create_user(phone=_unique_phone())
    phone = _sql("SELECT phone FROM auth.users WHERE id = :i", i=customer)
    review_on(customer)

    assert _request(client, phone=phone).status_code == 200
    deadline = time.monotonic() + 5
    while phone not in captured["phone"] and time.monotonic() < deadline:
        time.sleep(0.01)
    if captured["phone"][phone] == FIXED:
        pytest.skip("random code happened to equal the test code (1 in a million)")
    assert _error_code(_verify(client, FIXED, phone=phone)) == "OTP_INVALID"
    _sql("DELETE FROM auth.users WHERE id = :i", i=customer)


def test_flag_off_review_number_uses_the_ordinary_sms_flow(client, captured):
    _create_user(phone=STORE_REVIEW_PHONE)
    assert deps.settings.store_review_demo_enabled is False  # the default

    assert _request(client).status_code == 200
    deadline = time.monotonic() + 5
    while STORE_REVIEW_PHONE not in captured["phone"] and time.monotonic() < deadline:
        time.sleep(0.01)
    sms_code = captured["phone"][STORE_REVIEW_PHONE]
    if sms_code == FIXED:
        pytest.skip("random code happened to equal the test code (1 in a million)")
    assert _error_code(_verify(client, FIXED)) == "OTP_INVALID"
    assert _verify(client, sms_code).status_code == 200


def test_fixed_code_does_not_work_for_registration(client, captured, review_on):
    """Registration has its own channel: an SMS is sent, the fixed code fails."""
    review_on(uuid.uuid4())
    start = client.post(f"{A}/register/start", json={"name": "X", "phone": STORE_REVIEW_PHONE})
    assert start.status_code == 201
    sms_code = captured["phone"][STORE_REVIEW_PHONE]
    if sms_code == FIXED:
        pytest.skip("random code happened to equal the test code (1 in a million)")
    response = client.post(
        f"{A}/register/verify-otp",
        json={"registration_id": start.json()["data"]["registration_id"], "channel": "phone", "code": FIXED},
    )
    assert response.status_code == 401 and _error_code(response) == "OTP_INVALID"


def test_fixed_code_is_not_a_step_up_code(client, captured, review_on):
    """Reauthentication is unchanged: an old review session still needs a
    code sent by SMS, and the fixed code is not one."""
    user_id = _create_user(phone=STORE_REVIEW_PHONE)
    review_on(user_id)
    _request(client)
    tokens = _verify(client, FIXED).json()["data"]
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    _sql("UPDATE auth.sessions SET created_at = now() - interval '2 hours' WHERE user_id = :u", u=user_id)

    without = client.post(f"{A}/email/change/start", json={"new_email": _unique_email()}, headers=headers)
    assert without.status_code == 403 and _error_code(without) == "REAUTHENTICATION_REQUIRED"

    assert client.post(f"{A}/step-up/request", headers=headers).status_code == 200
    assert STORE_REVIEW_PHONE in captured["phone"]  # a real SMS, as for anyone
    if captured["phone"][STORE_REVIEW_PHONE] == FIXED:
        pytest.skip("random code happened to equal the test code (1 in a million)")
    with_fixed = client.post(
        f"{A}/email/change/start", json={"new_email": _unique_email(), "otp_code": FIXED}, headers=headers
    )
    assert with_fixed.status_code == 403 and _error_code(with_fixed) == "OTP_INVALID"


def test_otp_service_refuses_a_preset_code_on_any_other_channel_or_with_delivery():
    otp = OtpService(None, settings, email_sender=None, sms_sender=None)  # type: ignore[arg-type]
    for kwargs in (
        {"channel": "stepup_phone", "deliver": False},
        {"channel": "phone", "deliver": False},
        {"channel": "deletion_phone", "deliver": False},
        {"channel": "admin_phone", "deliver": False},
        {"channel": "login_phone", "deliver": True},
    ):
        with pytest.raises(ValueError):
            asyncio.run(otp.request(identifier=STORE_REVIEW_PHONE, preset_code=FIXED, **kwargs))


# ------------------------------------------------------------------
# Account policies still apply
# ------------------------------------------------------------------
@pytest.mark.parametrize(
    "state",
    [
        {"active": False},  # suspended by an admin
        {"deletion_requested": True},  # account deletion pending
        {"phone_verified": False},  # number not verified
    ],
)
def test_restricted_review_account_cannot_sign_in(client, review_on, state):
    review_on(_create_user(phone=STORE_REVIEW_PHONE, **state))
    assert _request(client).status_code == 200
    response = _verify(client, FIXED)
    assert response.status_code == 401
    assert response.json()["message"] == "Invalid credentials"


def test_deleted_review_account_cannot_sign_in(client, captured, review_on):
    review_on(_create_user(phone=STORE_REVIEW_PHONE, deleted=True))
    assert _request(client).status_code == 200
    assert _verify(client, FIXED).status_code == 401
    _settle(captured)
    assert captured["phone"] == {}  # the ordinary decoy: nothing sent


def test_review_session_ends_when_deletion_is_requested(client, review_on):
    user_id = _create_user(phone=STORE_REVIEW_PHONE)
    review_on(user_id)
    _request(client)
    tokens = _verify(client, FIXED).json()["data"]
    _sql("UPDATE auth.users SET deletion_requested_at = now() WHERE id = :u", u=user_id)
    assert client.post(f"{A}/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 401
    me = client.get(f"{A}/me", headers={"Authorization": f"Bearer {tokens['access_token']}"})
    assert me.status_code == 401


# ------------------------------------------------------------------
# Limits
# ------------------------------------------------------------------
def test_resend_cooldown_applies_to_the_review_number(client, review_on):
    review_on(_create_user(phone=STORE_REVIEW_PHONE))
    assert _request(client).status_code == 200
    again = _request(client)
    assert again.status_code == 429 and _error_code(again) == "OTP_COOLDOWN"


def test_daily_limit_applies_to_the_review_number(client, review_on, redis_sync, monkeypatch):
    monkeypatch.setattr(deps.settings, "otp_max_per_day_per_identifier", 2)
    review_on(_create_user(phone=STORE_REVIEW_PHONE))
    assert _request(client, redis_client=redis_sync).status_code == 200
    assert _request(client, redis_client=redis_sync).status_code == 200
    third = _request(client, redis_client=redis_sync)
    assert third.status_code == 429 and _error_code(third) == "OTP_DAILY_LIMIT"


def test_five_wrong_codes_burn_the_code(client, review_on):
    review_on(_create_user(phone=STORE_REVIEW_PHONE))
    _request(client)
    for _ in range(settings.otp_max_attempts):
        assert _error_code(_verify(client, "111111")) == "OTP_INVALID"
    locked = _verify(client, FIXED)
    assert locked.status_code == 429 and _error_code(locked) == "OTP_ATTEMPTS_EXCEEDED"


def test_repeated_wrong_codes_switch_the_fixed_code_off_for_a_day(client, captured, review_on, redis_sync):
    review_on(_create_user(phone=STORE_REVIEW_PHONE), max_failures=3)
    for _ in range(3):
        _request(client, redis_client=redis_sync)
        assert _error_code(_verify(client, "111111")) == "OTP_INVALID"
    assert 0 < redis_sync.ttl("store_review:locked") <= 86400

    # Now the number gets the ordinary SMS flow, and the fixed code fails.
    assert _request(client, redis_client=redis_sync).status_code == 200
    deadline = time.monotonic() + 5
    while STORE_REVIEW_PHONE not in captured["phone"] and time.monotonic() < deadline:
        time.sleep(0.01)
    if captured["phone"][STORE_REVIEW_PHONE] == FIXED:
        pytest.skip("random code happened to equal the test code (1 in a million)")
    assert _error_code(_verify(client, FIXED)) == "OTP_INVALID"


def test_expired_codes_do_not_count_towards_the_review_lock(client, review_on, redis_sync):
    review_on(_create_user(phone=STORE_REVIEW_PHONE), max_failures=2)
    for _ in range(3):
        assert _error_code(_verify(client, FIXED)) == "OTP_EXPIRED"
    assert not redis_sync.exists("store_review:locked")
    _request(client)
    assert _verify(client, FIXED).status_code == 200


def test_per_ip_verify_limit_applies(client, review_on):
    review_on(_create_user(phone=STORE_REVIEW_PHONE))
    statuses = [_verify(client, "111111").status_code for _ in range(31)]
    assert statuses[-1] == 429


# ------------------------------------------------------------------
# No enumeration, no leakage
# ------------------------------------------------------------------
def test_request_response_is_identical_for_review_ordinary_and_unknown_numbers(client, captured, review_on):
    review_on(_create_user(phone=STORE_REVIEW_PHONE))
    _, _, ordinary = _register_full_via_api(client, captured)
    responses = [_request(client, phone=p) for p in (STORE_REVIEW_PHONE, ordinary, _unique_phone())]
    assert {r.status_code for r in responses} == {200}
    assert len({r.content for r in responses}) == 1


@pytest.fixture
def logs():
    names = ("", "httpx", "httpcore", "uvicorn", "uvicorn.error", "uvicorn.access")
    loggers = [logging.getLogger(name) for name in names]
    saved = [(list(log.handlers), log.level, log.propagate) for log in loggers]
    stream = io.StringIO()
    configure_logging("auth-service", "DEBUG", protect_credentials=True)
    logging.getLogger().handlers[0].setStream(stream)
    yield stream
    for log, (handlers, level, propagate) in zip(loggers, saved):
        log.handlers[:], log.propagate = handlers, propagate
        log.setLevel(level)


def _events(stream: io.StringIO) -> list[str]:
    return [json.loads(line)["message"] for line in stream.getvalue().splitlines() if line.startswith("{")]


def test_code_and_number_never_reach_logs_or_responses(client, review_on, redis_sync, logs):
    review_on(_create_user(phone=STORE_REVIEW_PHONE), max_failures=2)
    bodies = []
    for code in ("999999", "888888"):
        bodies.append(_request(client, redis_client=redis_sync).text)
        bodies.append(_verify(client, code).text)
    bodies.append(_request(client, redis_client=redis_sync).text)
    bodies.append(_verify(client, FIXED).text)

    written = logs.getvalue()
    assert FIXED not in written and REVIEW_DIGITS not in written
    assert all(FIXED not in body and REVIEW_DIGITS not in body for body in bodies)
    events = _events(logs)
    assert "store_review.code_issued" in events
    assert "store_review.login_failed" in events
    assert "store_review.locked" in events
    # Locked after two wrong codes: the third sign-in used the ordinary flow.
    assert "store_review.code_refused_locked" in events


def test_successful_review_sign_in_is_logged_for_monitoring(client, review_on, logs):
    review_on(_create_user(phone=STORE_REVIEW_PHONE))
    _request(client)
    assert _verify(client, FIXED).status_code == 200
    assert "store_review.login_succeeded" in _events(logs)
    assert FIXED not in logs.getvalue()


def test_code_never_appears_in_settings_repr_or_config_errors():
    good = Settings(
        STORE_REVIEW_DEMO_ENABLED=True, STORE_REVIEW_DEMO_USER_ID=str(uuid.uuid4()), STORE_REVIEW_DEMO_OTP=FIXED
    )
    assert FIXED not in repr(good)
    for bad in (
        {"STORE_REVIEW_DEMO_USER_ID": "", "STORE_REVIEW_DEMO_OTP": FIXED},
        {"STORE_REVIEW_DEMO_USER_ID": str(uuid.uuid4()), "STORE_REVIEW_DEMO_OTP": "12345"},
        {"STORE_REVIEW_DEMO_USER_ID": str(uuid.uuid4()), "STORE_REVIEW_DEMO_OTP": "12a456"},
        {"STORE_REVIEW_DEMO_USER_ID": str(uuid.uuid4()), "STORE_REVIEW_DEMO_OTP": ""},
    ):
        with pytest.raises(ValidationError) as exc_info:
            Settings(STORE_REVIEW_DEMO_ENABLED=True, **bad)
        assert FIXED not in str(exc_info.value) and "12a456" not in str(exc_info.value)


def test_flag_is_off_by_default():
    fresh = Settings()
    assert fresh.store_review_demo_enabled is False
    assert fresh.store_review_demo_otp == ""


# ------------------------------------------------------------------
# Provisioning script
# ------------------------------------------------------------------
async def _provision(db_session, email, *, apply=True):
    return await provisioning.provision(db_session, email=email, name="Sendlo App Review", apply=apply)


@pytest.mark.asyncio
async def test_provisioning_dry_run_changes_nothing(db_session):
    outcome = await _provision(db_session, _unique_email(), apply=False)
    assert outcome.action == "would_create" and outcome.user_id is None
    count = (await db_session.execute(text("SELECT count(*) FROM auth.users WHERE phone = :p"), {"p": STORE_REVIEW_PHONE})).scalar()
    assert count == 0


@pytest.mark.asyncio
async def test_provisioning_creates_once_then_identifies(db_session):
    email = _unique_email()
    created = await _provision(db_session, email)
    assert created.action == "created"
    row = (await db_session.execute(
        text("SELECT phone, phone_verified_at, email_verified_at, is_active FROM auth.users WHERE id = :i"),
        {"i": created.user_id},
    )).one()
    assert row.phone == STORE_REVIEW_PHONE and row.phone_verified_at and row.email_verified_at and row.is_active

    again = await _provision(db_session, email.upper())
    assert again.action == "identified" and again.user_id == created.user_id


@pytest.mark.asyncio
async def test_provisioning_refuses_a_number_held_by_another_account(db_session):
    first = await _provision(db_session, _unique_email())
    outcome = await _provision(db_session, _unique_email())
    assert outcome.action == "refused" and outcome.user_id is None
    assert first.user_id is not None


@pytest.mark.asyncio
async def test_provisioning_refuses_an_email_held_by_another_account(db_session):
    email = _unique_email()
    await db_session.execute(
        text("INSERT INTO auth.users (id, name, email, phone, is_active) VALUES (:i, 'C', :e, :p, true)"),
        {"i": uuid.uuid4(), "e": email, "p": _unique_phone()},
    )
    outcome = await _provision(db_session, email)
    assert outcome.action == "refused"


@pytest.mark.asyncio
async def test_provisioning_does_not_repair_a_restricted_review_account(db_session):
    email = _unique_email()
    created = await _provision(db_session, email)
    await db_session.execute(text("UPDATE auth.users SET is_active = false WHERE id = :i"), {"i": created.user_id})
    await db_session.flush()
    db_session.expunge_all()
    outcome = await _provision(db_session, email)
    assert outcome.action == "refused" and "suspended" in outcome.detail
    still = (await db_session.execute(text("SELECT is_active FROM auth.users WHERE id = :i"), {"i": created.user_id})).scalar()
    assert still is False


# ------------------------------------------------------------------
# The unified route (docs/auth/UNIFIED_AUTH.md): the current apps use it
# ------------------------------------------------------------------
def test_fixed_code_works_on_the_unified_route_too(client, captured, review_on):
    user_id = _create_user(phone=STORE_REVIEW_PHONE)
    review_on(user_id)
    assert client.post(f"{A}/phone/start", json={"phone": STORE_REVIEW_PHONE}).status_code == 200
    response = client.post(f"{A}/phone/verify", json={"phone": STORE_REVIEW_PHONE, "code": FIXED})
    assert response.status_code == 200
    me = client.get(f"{A}/me", headers={"Authorization": f"Bearer {response.json()['data']['access_token']}"})
    assert me.json()["data"]["id"] == str(user_id)
    assert captured["phone"] == {}


def test_fixed_code_never_creates_an_account_on_the_unified_route(client, captured, review_on):
    """Flag on but the number has no account: the ordinary flow, with a random
    code by SMS."""
    review_on(uuid.uuid4())
    client.post(f"{A}/phone/start", json={"phone": STORE_REVIEW_PHONE})
    assert captured["phone"][STORE_REVIEW_PHONE] != FIXED
    response = client.post(f"{A}/phone/verify", json={"phone": STORE_REVIEW_PHONE, "code": FIXED})
    assert response.status_code == 401
    assert _sql("SELECT count(*) FROM auth.users WHERE phone = :p", p=STORE_REVIEW_PHONE) == 0

"""API-layer tests for `/api/v1/internal/otp/*` — admin-scoped OTP send/
verify, consumed only by admin-service's sign-in. Uses a real Redis-backed
`otp_service` (same as `test_otp_service.py`), on the `admin_*` channels.
"""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import app

settings = get_settings()


def _admin_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {settings.admin_service_credential}",
        "X-Admin-Service-Identity": "admin-service",
        "X-Admin-User-ID": "admin-test",
    }


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_otp_request_requires_service_credential(client):
    response = client.post("/api/v1/internal/otp/request", json={"identifier": "someone@example.com"})
    assert response.status_code == 401


def test_otp_verify_requires_service_credential(client):
    response = client.post(
        "/api/v1/internal/otp/verify", json={"identifier": "someone@example.com", "code": "123456"}
    )
    assert response.status_code == 401


def test_otp_request_succeeds_with_valid_credential(client, monkeypatch):
    """Email is faked, same as `test_otp_request_then_verify_round_trip`
    below — this route's job is to accept the request and enqueue an OTP,
    not to prove a real SMTP relay is reachable, and no test in this suite
    should depend on one being configured."""
    from app.api.deps import otp_service

    async def _fake_send_otp_email(*, to: str, code: str) -> None:
        return None

    monkeypatch.setattr(otp_service._email_sender, "send_otp_email", _fake_send_otp_email)

    response = client.post(
        "/api/v1/internal/otp/request",
        headers=_admin_headers(),
        json={"identifier": f"otp-test-{id(client)}@example.com"},
    )
    assert response.status_code == 200


def test_otp_verify_rejects_a_code_that_was_never_requested(client):
    response = client.post(
        "/api/v1/internal/otp/verify",
        headers=_admin_headers(),
        json={"identifier": "never-requested@example.com", "code": "000000"},
    )
    # 422, not 401 — see the route's own docstring: a routine "wrong code"
    # must never collide with the service-credential's own 401 meaning.
    assert response.status_code == 422
    assert response.json()["errors"]


def test_otp_request_then_verify_round_trip(client, monkeypatch):
    """Captures the real code off the app's own `otp_service` singleton's
    `_email_sender.send_otp_email` call — same idea as `test_otp_service.py`'s
    `FakeEmailSender.sent`, applied to the actual singleton these routes use
    (not a fresh, disconnected `OtpService` instance). The request itself
    goes through `client.post(...)`, not a direct `await otp_service.request(...)`
    call — mixing a directly-awaited call (pytest-asyncio's per-function
    loop) with `TestClient`'s own internal loop against the same
    module-level `redis_client` singleton hits the cross-event-loop pool
    issue documented elsewhere in this codebase (e.g.
    `analytics-service/tests/conftest.py`); routing every call through
    `client` keeps everything on one loop."""
    from app.api.deps import otp_service

    captured: dict[str, str] = {}

    async def _capture(*, to: str, code: str) -> None:
        captured["code"] = code

    monkeypatch.setattr(otp_service._email_sender, "send_otp_email", _capture)

    # Unique per test run — a hardcoded identifier would hit `OtpService`'s
    # own per-identifier resend cooldown (a real Redis key with a TTL that
    # outlives a single pytest invocation) on the very next rerun.
    identifier = f"round-trip-admin-otp-{uuid.uuid4().hex[:10]}@example.com"
    request_response = client.post(
        "/api/v1/internal/otp/request", headers=_admin_headers(), json={"identifier": identifier}
    )
    assert request_response.status_code == 200
    assert "code" in captured

    verify_response = client.post(
        "/api/v1/internal/otp/verify",
        headers=_admin_headers(),
        json={"identifier": identifier, "code": captured["code"]},
    )
    assert verify_response.status_code == 200


def _capture_sms(monkeypatch) -> dict[str, str]:
    from app.api.deps import otp_service

    captured: dict[str, str] = {}

    async def _capture(*, phone: str, code: str) -> None:
        captured[phone] = code

    monkeypatch.setattr(otp_service._sms_sender, "send_otp_sms", _capture)
    return captured


def _phone() -> str:
    return f"+9195{uuid.uuid4().int % 10**8:08d}"


def test_admin_phone_round_trip_is_single_use(client, monkeypatch):
    captured, phone = _capture_sms(monkeypatch), _phone()
    body = {"channel": "admin_phone", "identifier": phone}
    assert client.post("/api/v1/internal/otp/request", headers=_admin_headers(), json=body).status_code == 200

    verify = {**body, "code": captured[phone]}
    assert client.post("/api/v1/internal/otp/verify", headers=_admin_headers(), json=verify).status_code == 200
    replay = client.post("/api/v1/internal/otp/verify", headers=_admin_headers(), json=verify)
    assert replay.status_code == 422
    assert replay.json()["errors"][0]["code"] == "OTP_EXPIRED"


def test_undelivered_request_looks_the_same_but_sends_nothing(client, monkeypatch):
    captured, phone = _capture_sms(monkeypatch), _phone()
    body = {"channel": "admin_phone", "identifier": phone, "deliver": False}
    assert client.post("/api/v1/internal/otp/request", headers=_admin_headers(), json=body).status_code == 200
    assert captured == {}
    wrong = client.post(
        "/api/v1/internal/otp/verify", headers=_admin_headers(), json={**body, "code": "nope"}
    )
    assert wrong.json()["errors"][0]["code"] == "OTP_INVALID"


def test_only_admin_channels_are_reachable(client):
    """admin-service must not be able to mint a creator's sign-in code."""
    for path, extra in (("request", {}), ("verify", {"code": "000000"})):
        response = client.post(
            f"/api/v1/internal/otp/{path}", headers=_admin_headers(),
            json={"channel": "login_phone", "identifier": _phone(), **extra},
        )
        assert response.status_code == 422


def test_an_admin_number_must_be_an_indian_mobile_number(client, monkeypatch):
    captured = _capture_sms(monkeypatch)
    for path, extra in (("request", {}), ("verify", {"code": "000000"})):
        response = client.post(
            f"/api/v1/internal/otp/{path}", headers=_admin_headers(),
            json={"channel": "admin_phone", "identifier": "+14155552671", **extra},
        )
        assert response.status_code == 422
        assert response.json()["errors"][0]["field"] == "phone"
    assert captured == {}

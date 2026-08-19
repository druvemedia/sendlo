"""Tests for `AndroidPushProvider` (FCM HTTP v1) — no real Firebase
project/service account exists in this environment (plan §17 item 5), so
both HTTP calls (`httpx.AsyncClient.post` — OAuth2 token fetch AND the FCM
send itself) are monkeypatched at the boundary. The RS256 JWT-bearer
assertion signing is real (a real RSA keypair generated for the test) —
only the actual network calls to Google are faked.
"""

import json

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.core.config import Settings
from app.providers.fcm_android import AndroidPushProvider


def _service_account_json() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_key_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM, format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    return json.dumps({
        "client_email": "test@test-project.iam.gserviceaccount.com",
        "private_key": private_key_pem,
        "token_uri": "https://oauth2.googleapis.com/token",
    })


def _configured_settings() -> Settings:
    return Settings(FCM_PROJECT_ID="test-project", FCM_SERVICE_ACCOUNT_JSON=_service_account_json())


class _FakeResponse:
    def __init__(self, *, status_code: int, body: dict | None = None) -> None:
        self.status_code = status_code
        self._body = body or {}

    def json(self) -> dict:
        return self._body

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("error", request=None, response=self)


def _mock_calls(monkeypatch, *, send_response: _FakeResponse | Exception):
    calls = {"token": 0, "send": 0}

    async def fake_post(self, url, **kwargs):
        if "oauth2.googleapis.com" in url:
            calls["token"] += 1
            return _FakeResponse(status_code=200, body={"access_token": "fake-token", "expires_in": 3600})
        calls["send"] += 1
        if isinstance(send_response, Exception):
            raise send_response
        return send_response

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    return calls


def test_is_configured_reflects_settings():
    """Gate 8 provider-health signal — public so `DashboardService` can
    call it from outside this class."""
    assert AndroidPushProvider(Settings()).is_configured() is False
    assert AndroidPushProvider(_configured_settings()).is_configured() is True


@pytest.mark.asyncio
async def test_not_configured_returns_retryable_failure_without_network_call(monkeypatch):
    provider = AndroidPushProvider(Settings())

    async def fail_if_called(self, *args, **kwargs):
        raise AssertionError("should never attempt a network call when not configured")

    monkeypatch.setattr(httpx.AsyncClient, "post", fail_if_called)

    result = await provider.send(credential={"registration_token": "tok"}, title="t", body="b", data={})

    assert result.success is False
    assert result.retryable is True
    assert "not configured" in result.error


@pytest.mark.asyncio
async def test_missing_registration_token_in_credential_is_permanent_failure():
    provider = AndroidPushProvider(_configured_settings())
    result = await provider.send(credential={}, title="t", body="b", data={})
    assert result.success is False
    assert result.retryable is False


@pytest.mark.asyncio
async def test_success_returns_provider_message_id(monkeypatch):
    provider = AndroidPushProvider(_configured_settings())
    calls = _mock_calls(monkeypatch, send_response=_FakeResponse(status_code=200, body={"name": "projects/x/messages/1"}))

    result = await provider.send(credential={"registration_token": "tok-123"}, title="t", body="b", data={"deep_link": "x"})

    assert result.success is True
    assert result.provider_message_id == "projects/x/messages/1"
    assert calls["token"] == 1
    assert calls["send"] == 1


@pytest.mark.asyncio
async def test_access_token_is_cached_across_calls(monkeypatch):
    provider = AndroidPushProvider(_configured_settings())
    calls = _mock_calls(monkeypatch, send_response=_FakeResponse(status_code=200, body={"name": "x"}))

    await provider.send(credential={"registration_token": "tok-1"}, title="t", body="b", data={})
    await provider.send(credential={"registration_token": "tok-2"}, title="t", body="b", data={})

    assert calls["token"] == 1  # reused the cached token, not fetched twice
    assert calls["send"] == 2


@pytest.mark.asyncio
async def test_unregistered_status_is_permanent_not_retryable(monkeypatch):
    provider = AndroidPushProvider(_configured_settings())
    _mock_calls(
        monkeypatch,
        send_response=_FakeResponse(status_code=404, body={"error": {"status": "UNREGISTERED"}}),
    )

    result = await provider.send(credential={"registration_token": "tok-123"}, title="t", body="b", data={})

    assert result.success is False
    assert result.retryable is False
    assert result.error == "UNREGISTERED"


@pytest.mark.asyncio
async def test_invalid_argument_status_is_permanent_not_retryable(monkeypatch):
    provider = AndroidPushProvider(_configured_settings())
    _mock_calls(
        monkeypatch,
        send_response=_FakeResponse(status_code=400, body={"error": {"status": "INVALID_ARGUMENT"}}),
    )

    result = await provider.send(credential={"registration_token": "tok-123"}, title="t", body="b", data={})

    assert result.success is False
    assert result.retryable is False


@pytest.mark.asyncio
async def test_unavailable_status_is_retryable(monkeypatch):
    provider = AndroidPushProvider(_configured_settings())
    _mock_calls(
        monkeypatch,
        send_response=_FakeResponse(status_code=503, body={"error": {"status": "UNAVAILABLE"}}),
    )

    result = await provider.send(credential={"registration_token": "tok-123"}, title="t", body="b", data={})

    assert result.success is False
    assert result.retryable is True


@pytest.mark.asyncio
async def test_network_error_on_send_is_retryable(monkeypatch):
    provider = AndroidPushProvider(_configured_settings())
    _mock_calls(monkeypatch, send_response=httpx.ConnectError("could not connect"))

    result = await provider.send(credential={"registration_token": "tok-123"}, title="t", body="b", data={})

    assert result.success is False
    assert result.retryable is True


@pytest.mark.asyncio
async def test_token_fetch_failure_is_retryable(monkeypatch):
    provider = AndroidPushProvider(_configured_settings())

    async def fake_post(self, url, **kwargs):
        raise httpx.ConnectError("could not reach oauth2 endpoint")

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    result = await provider.send(credential={"registration_token": "tok-123"}, title="t", body="b", data={})

    assert result.success is False
    assert result.retryable is True

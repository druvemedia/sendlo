"""Tests for `ApnsProvider` — no real Apple Developer account/credentials
exist in this environment (plan §17 item 5), so the network call
(`httpx.AsyncClient.post`) is monkeypatched at the boundary, same
isolation shape as `test_email_smtp_provider.py`'s `aiosmtplib.send`
monkeypatch. The ES256 JWT signing itself is real (a real EC keypair
generated for the test) — only the actual HTTP call to Apple is faked.
"""

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from app.core.config import Settings
from app.providers.apns import ApnsProvider


def _ec_private_key_pem() -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(
        encoding=serialization.Encoding.PEM, format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()


def _configured_settings() -> Settings:
    return Settings(
        APNS_KEY_ID="KEYID123", APNS_TEAM_ID="TEAM123", APNS_AUTH_KEY_CONTENT=_ec_private_key_pem(),
        APNS_BUNDLE_ID="com.sendlo.app", APNS_USE_SANDBOX=True,
    )


class _FakeResponse:
    def __init__(self, *, status_code: int, headers: dict | None = None, body: dict | None = None) -> None:
        self.status_code = status_code
        self.headers = headers or {}
        self._body = body or {}

    def json(self) -> dict:
        return self._body


def test_is_configured_reflects_settings():
    """Gate 8 provider-health signal — public so `DashboardService` can
    call it from outside this class."""
    assert ApnsProvider(Settings()).is_configured() is False
    assert ApnsProvider(_configured_settings()).is_configured() is True


@pytest.mark.asyncio
async def test_not_configured_returns_retryable_failure_without_network_call(monkeypatch):
    provider = ApnsProvider(Settings())  # every APNS_* field empty

    async def fail_if_called(self, *args, **kwargs):
        raise AssertionError("should never attempt a network call when not configured")

    monkeypatch.setattr(httpx.AsyncClient, "post", fail_if_called)

    result = await provider.send(credential={"device_token": "abc"}, title="t", body="b", data={})

    assert result.success is False
    assert result.retryable is True
    assert "not configured" in result.error


@pytest.mark.asyncio
async def test_missing_device_token_in_credential_is_permanent_failure():
    provider = ApnsProvider(_configured_settings())
    result = await provider.send(credential={}, title="t", body="b", data={})
    assert result.success is False
    assert result.retryable is False


@pytest.mark.asyncio
async def test_success_returns_provider_message_id(monkeypatch):
    provider = ApnsProvider(_configured_settings())

    async def fake_post(self, url, *, json, headers):
        assert "device/tok-123" in url
        assert headers["apns-topic"] == "com.sendlo.app"
        assert json["aps"]["alert"]["title"] == "t"
        return _FakeResponse(status_code=200, headers={"apns-id": "apns-msg-1"})

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    result = await provider.send(credential={"device_token": "tok-123"}, title="t", body="b", data={})

    assert result.success is True
    assert result.provider_message_id == "apns-msg-1"


@pytest.mark.asyncio
async def test_bad_device_token_reason_is_permanent_not_retryable(monkeypatch):
    provider = ApnsProvider(_configured_settings())

    async def fake_post(self, url, *, json, headers):
        return _FakeResponse(status_code=400, body={"reason": "BadDeviceToken"})

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    result = await provider.send(credential={"device_token": "tok-123"}, title="t", body="b", data={})

    assert result.success is False
    assert result.retryable is False
    assert result.error == "BadDeviceToken"


@pytest.mark.asyncio
async def test_unregistered_reason_is_permanent_not_retryable(monkeypatch):
    provider = ApnsProvider(_configured_settings())

    async def fake_post(self, url, *, json, headers):
        return _FakeResponse(status_code=410, body={"reason": "Unregistered"})

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    result = await provider.send(credential={"device_token": "tok-123"}, title="t", body="b", data={})

    assert result.success is False
    assert result.retryable is False


@pytest.mark.asyncio
async def test_internal_server_error_reason_is_retryable(monkeypatch):
    provider = ApnsProvider(_configured_settings())

    async def fake_post(self, url, *, json, headers):
        return _FakeResponse(status_code=500, body={"reason": "InternalServerError"})

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    result = await provider.send(credential={"device_token": "tok-123"}, title="t", body="b", data={})

    assert result.success is False
    assert result.retryable is True


@pytest.mark.asyncio
async def test_network_error_is_retryable(monkeypatch):
    provider = ApnsProvider(_configured_settings())

    async def fake_post(self, url, *, json, headers):
        raise httpx.ConnectError("could not connect")

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    result = await provider.send(credential={"device_token": "tok-123"}, title="t", body="b", data={})

    assert result.success is False
    assert result.retryable is True

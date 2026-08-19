"""Tests for `WebPushProvider` — no real VAPID keypair exists in this
environment (plan §17 item 5), so `pywebpush.webpush()` (which does its
own blocking HTTP call) is monkeypatched at the boundary, same isolation
shape as `test_email_smtp_provider.py`'s `aiosmtplib.send` monkeypatch.
"""

import pytest
from pywebpush import WebPushException

from app.core.config import Settings
from app.providers.webpush import WebPushProvider

_SUBSCRIPTION = {"endpoint": "https://push.example/abc", "keys": {"p256dh": "p", "auth": "a"}}


def _configured_settings() -> Settings:
    return Settings(
        VAPID_PUBLIC_KEY="pub", VAPID_PRIVATE_KEY="priv", VAPID_SUBJECT="mailto:ops@sendlo.app",
    )


class _FakeResponse:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


def test_is_configured_reflects_settings():
    """Gate 8 provider-health signal — public so `DashboardService` can
    call it from outside this class."""
    assert WebPushProvider(Settings()).is_configured() is False
    assert WebPushProvider(_configured_settings()).is_configured() is True


@pytest.mark.asyncio
async def test_not_configured_returns_retryable_failure_without_calling_webpush(monkeypatch):
    provider = WebPushProvider(Settings())  # every VAPID_* field empty

    def fail_if_called(**kwargs):
        raise AssertionError("should never call webpush() when not configured")

    monkeypatch.setattr("app.providers.webpush.webpush", fail_if_called)

    result = await provider.send(credential=_SUBSCRIPTION, title="t", body="b", data={})

    assert result.success is False
    assert result.retryable is True
    assert "not configured" in result.error


@pytest.mark.asyncio
async def test_missing_endpoint_or_keys_is_permanent_failure():
    provider = WebPushProvider(_configured_settings())
    result = await provider.send(credential={"endpoint": "https://push.example/x"}, title="t", body="b", data={})
    assert result.success is False
    assert result.retryable is False


@pytest.mark.asyncio
async def test_success_returns_provider_result(monkeypatch):
    provider = WebPushProvider(_configured_settings())
    captured = {}

    def fake_webpush(*, subscription_info, data, vapid_private_key, vapid_claims):
        captured["subscription_info"] = subscription_info
        captured["data"] = data
        captured["vapid_claims"] = vapid_claims

    monkeypatch.setattr("app.providers.webpush.webpush", fake_webpush)

    result = await provider.send(credential=_SUBSCRIPTION, title="t", body="b", data={"deep_link": "x"})

    assert result.success is True
    assert captured["subscription_info"] == _SUBSCRIPTION
    assert "t" in captured["data"]
    assert captured["vapid_claims"]["sub"] == "mailto:ops@sendlo.app"


@pytest.mark.asyncio
async def test_410_gone_is_permanent_not_retryable(monkeypatch):
    provider = WebPushProvider(_configured_settings())

    def fake_webpush(**kwargs):
        raise WebPushException("Push subscription expired", response=_FakeResponse(410))

    monkeypatch.setattr("app.providers.webpush.webpush", fake_webpush)

    result = await provider.send(credential=_SUBSCRIPTION, title="t", body="b", data={})

    assert result.success is False
    assert result.retryable is False


@pytest.mark.asyncio
async def test_404_not_found_is_permanent_not_retryable(monkeypatch):
    provider = WebPushProvider(_configured_settings())

    def fake_webpush(**kwargs):
        raise WebPushException("Push subscription not found", response=_FakeResponse(404))

    monkeypatch.setattr("app.providers.webpush.webpush", fake_webpush)

    result = await provider.send(credential=_SUBSCRIPTION, title="t", body="b", data={})

    assert result.success is False
    assert result.retryable is False


@pytest.mark.asyncio
async def test_503_is_retryable(monkeypatch):
    provider = WebPushProvider(_configured_settings())

    def fake_webpush(**kwargs):
        raise WebPushException("Push service unavailable", response=_FakeResponse(503))

    monkeypatch.setattr("app.providers.webpush.webpush", fake_webpush)

    result = await provider.send(credential=_SUBSCRIPTION, title="t", body="b", data={})

    assert result.success is False
    assert result.retryable is True


@pytest.mark.asyncio
async def test_exception_with_no_response_is_retryable(monkeypatch):
    provider = WebPushProvider(_configured_settings())

    def fake_webpush(**kwargs):
        raise WebPushException("network error", response=None)

    monkeypatch.setattr("app.providers.webpush.webpush", fake_webpush)

    result = await provider.send(credential=_SUBSCRIPTION, title="t", body="b", data={})

    assert result.success is False
    assert result.retryable is True

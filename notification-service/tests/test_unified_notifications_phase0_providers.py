"""Unified Notifications Phase 0 — provider hardening. Network calls are
monkeypatched at the httpx / pywebpush boundary; nothing is ever sent.

- APNs provider JWT cached ~50 min, refreshed after expiry or when Apple
  refuses it; per-device APNs host; a bad signing key never raises and never
  invalidates the device token; no device token in errors.
- FCM carries the Android channel id and priority; no token in errors.
- Web Push: an unexpected exception is a retryable result, not a crash.
"""

import json

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

import app.providers.apns as apns_module
from app.core.config import Settings
from app.providers.apns import ApnsProvider
from app.providers.fcm_android import AndroidPushProvider
from app.providers.webpush import WebPushProvider

DEVICE_TOKEN = "ab" * 32


def _ec_pem() -> str:
    return ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


def _apns_settings(**overrides) -> Settings:
    values = dict(
        APNS_KEY_ID="KEYID123", APNS_TEAM_ID="TEAM123", APNS_AUTH_KEY_CONTENT=_ec_pem(),
        APNS_BUNDLE_ID="com.sendlo.mobile", APNS_USE_SANDBOX=True,
    )
    values.update(overrides)
    return Settings(**values)


class _Resp:
    def __init__(self, status_code: int, body: dict | None = None, headers: dict | None = None) -> None:
        self.status_code, self._body, self.headers = status_code, body or {}, headers or {}

    def json(self) -> dict:
        return self._body

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("error", request=None, response=self)


def _record_posts(monkeypatch, responses):
    calls = []
    queue = list(responses)

    async def fake_post(self, url, **kwargs):
        calls.append({"url": url, **kwargs})
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    return calls


@pytest.mark.asyncio
async def test_apns_provider_token_is_reused_within_the_ttl(monkeypatch):
    provider = ApnsProvider(_apns_settings())
    calls = _record_posts(monkeypatch, [_Resp(200, headers={"apns-id": "1"})])

    for _ in range(5):
        assert (await provider.send(credential={"device_token": DEVICE_TOKEN}, title="t", body="b", data={})).success

    assert len({c["headers"]["authorization"] for c in calls}) == 1


@pytest.mark.asyncio
async def test_apns_provider_token_is_refreshed_after_the_ttl(monkeypatch):
    settings = _apns_settings(APNS_PROVIDER_TOKEN_TTL_SECONDS=3000)
    provider = ApnsProvider(settings)
    calls = _record_posts(monkeypatch, [_Resp(200)])
    clock = {"now": 1_000_000.0}
    monkeypatch.setattr(apns_module.time, "time", lambda: clock["now"])

    await provider.send(credential={"device_token": DEVICE_TOKEN}, title="t", body="b", data={})
    clock["now"] += 2999
    await provider.send(credential={"device_token": DEVICE_TOKEN}, title="t", body="b", data={})
    clock["now"] += 2
    await provider.send(credential={"device_token": DEVICE_TOKEN}, title="t", body="b", data={})

    tokens = [c["headers"]["authorization"] for c in calls]
    assert tokens[0] == tokens[1] != tokens[2]


@pytest.mark.asyncio
async def test_apns_expired_provider_token_is_dropped_and_retryable(monkeypatch):
    provider = ApnsProvider(_apns_settings())
    clock = {"now": 2_000_000.0}
    monkeypatch.setattr(apns_module.time, "time", lambda: clock["now"])
    calls = _record_posts(monkeypatch, [_Resp(403, {"reason": "ExpiredProviderToken"}), _Resp(200)])

    first = await provider.send(credential={"device_token": DEVICE_TOKEN}, title="t", body="b", data={})
    clock["now"] += 1  # a new iat, so a re-signed token differs
    second = await provider.send(credential={"device_token": DEVICE_TOKEN}, title="t", body="b", data={})

    assert first.success is False and first.retryable is True
    assert second.success is True
    assert calls[0]["headers"]["authorization"] != calls[1]["headers"]["authorization"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "environment,use_sandbox,expected_host",
    [
        ("production", True, "api.push.apple.com"),
        ("sandbox", False, "api.sandbox.push.apple.com"),
        (None, True, "api.sandbox.push.apple.com"),
        (None, False, "api.push.apple.com"),
    ],
)
async def test_apns_host_follows_the_device_environment(monkeypatch, environment, use_sandbox, expected_host):
    provider = ApnsProvider(_apns_settings(APNS_USE_SANDBOX=use_sandbox))
    calls = _record_posts(monkeypatch, [_Resp(200)])
    credential = {"device_token": DEVICE_TOKEN}
    if environment:
        credential["environment"] = environment

    await provider.send(credential=credential, title="t", body="b", data={})

    assert calls[0]["url"].startswith(f"https://{expected_host}/3/device/")
    assert calls[0]["headers"]["apns-priority"] == "10"


@pytest.mark.asyncio
async def test_apns_bad_signing_key_is_retryable_and_never_raises(monkeypatch):
    provider = ApnsProvider(_apns_settings(APNS_AUTH_KEY_CONTENT="-----BEGIN PRIVATE KEY-----\nnot a key\n"))
    calls = _record_posts(monkeypatch, [_Resp(200)])

    result = await provider.send(credential={"device_token": DEVICE_TOKEN}, title="t", body="b", data={})

    assert result.success is False
    assert result.retryable is True  # never invalidates the device token: the key is the problem
    assert calls == []


@pytest.mark.asyncio
async def test_apns_network_error_text_never_contains_the_device_token(monkeypatch):
    provider = ApnsProvider(_apns_settings())
    _record_posts(monkeypatch, [httpx.ConnectError(f"failed to reach /3/device/{DEVICE_TOKEN}")])

    result = await provider.send(credential={"device_token": DEVICE_TOKEN}, title="t", body="b", data={})

    assert result.retryable is True
    assert DEVICE_TOKEN not in (result.error or "")


def _fcm_settings(**overrides) -> Settings:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    account = json.dumps({"client_email": "t@p.iam.gserviceaccount.com", "private_key": key,
                          "token_uri": "https://oauth2.googleapis.com/token"})
    return Settings(FCM_PROJECT_ID="p", FCM_SERVICE_ACCOUNT_JSON=account, **overrides)


def _fcm_posts(monkeypatch, send_response):
    sends = []

    async def fake_post(self, url, **kwargs):
        if "oauth2.googleapis.com" in url:
            return _Resp(200, {"access_token": "x", "expires_in": 3600})
        sends.append(kwargs)
        if isinstance(send_response, Exception):
            raise send_response
        return send_response

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    return sends


@pytest.mark.asyncio
async def test_fcm_message_carries_android_channel_and_priority(monkeypatch):
    provider = AndroidPushProvider(_fcm_settings(FCM_ANDROID_CHANNEL_ID="alerts", FCM_ANDROID_PRIORITY="normal"))
    sends = _fcm_posts(monkeypatch, _Resp(200, {"name": "m/1"}))

    await provider.send(credential={"registration_token": "tok" * 10}, title="t", body="b", data={})

    android = sends[0]["json"]["message"]["android"]
    assert android == {"priority": "normal", "notification": {"channel_id": "alerts"}}


@pytest.mark.asyncio
async def test_fcm_defaults_are_high_priority_and_the_sendlo_channel(monkeypatch):
    provider = AndroidPushProvider(_fcm_settings())
    sends = _fcm_posts(monkeypatch, _Resp(200, {"name": "m/1"}))

    await provider.send(credential={"registration_token": "tok" * 10}, title="t", body="b", data={})

    assert sends[0]["json"]["message"]["android"] == {"priority": "high", "notification": {"channel_id": "sendlo_default"}}


@pytest.mark.asyncio
async def test_fcm_errors_never_contain_the_registration_token(monkeypatch):
    token = "secret-registration-token-1234567890"
    provider = AndroidPushProvider(_fcm_settings())
    _fcm_posts(monkeypatch, httpx.ReadTimeout(f"timed out sending {token}"))

    result = await provider.send(credential={"registration_token": token}, title="t", body="b", data={})

    assert result.retryable is True
    assert token not in (result.error or "")


@pytest.mark.asyncio
async def test_fcm_malformed_service_account_is_retryable_not_a_crash():
    provider = AndroidPushProvider(Settings(FCM_PROJECT_ID="p", FCM_SERVICE_ACCOUNT_JSON="{not json"))
    result = await provider.send(credential={"registration_token": "tok" * 10}, title="t", body="b", data={})
    assert result.success is False and result.retryable is True


@pytest.mark.asyncio
async def test_webpush_unexpected_exception_is_a_retryable_result(monkeypatch):
    provider = WebPushProvider(Settings(VAPID_PUBLIC_KEY="pub", VAPID_PRIVATE_KEY="priv", VAPID_SUBJECT="mailto:x@y.z"))

    def boom(**kwargs):
        raise TypeError("bad key material for https://fcm.googleapis.com/fcm/send/secret-endpoint")

    monkeypatch.setattr("app.providers.webpush.webpush", boom)
    result = await provider.send(
        credential={"endpoint": "https://fcm.googleapis.com/fcm/send/secret-endpoint", "keys": {"p256dh": "a", "auth": "b"}},
        title="t", body="b", data={},
    )
    assert result.success is False and result.retryable is True
    assert "secret-endpoint" not in (result.error or "")

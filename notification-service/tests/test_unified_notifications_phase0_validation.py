"""Unified Notifications Phase 0 — pure checks (no database): the link route
map and sanitisers, the device-registration request schema and the token hash."""

import hashlib

import pytest
from pydantic import ValidationError

from app.core.device_token_hash import token_hash
from app.core.notification_links import ROUTE_MAP, safe_action_url, safe_deep_link, safe_email_url
from app.models.enums import Platform
from app.schemas.device_token import RegisterDeviceTokenRequest

APP = "https://app.sendlo.app"
IOS_TOKEN = "AB" * 32
FCM_TOKEN = "fGh1:APA91b" + "x" * 140


# ---------------------------------------------------------------- route map / links

def test_route_map_paths_are_themselves_safe():
    for destination in ROUTE_MAP.values():
        assert safe_action_url(destination.in_app_path, app_origin=APP) == destination.in_app_path
        assert safe_deep_link(destination.deep_link) == destination.deep_link


@pytest.mark.parametrize(
    "url,expected",
    [
        ("/billing", "/billing"),
        ("/instagram?tab=automations#top", "/instagram?tab=automations#top"),
        (f"{APP}/billing", "/billing"),
        ("HTTPS://APP.SENDLO.APP/billing", "/billing"),
        ("https://app.sendlo.app.evil.example/billing", None),
        ("https://user@app.sendlo.app/billing", None),
        ("http://app.sendlo.app/billing", None),  # scheme differs from the approved origin
        ("//evil.example", None),
        ("/\\evil.example", None),
        ("/%5cevil.example", None),
        ("/a/../../admin", None),
        ("/a/%2E%2E/admin", None),
        ("/a%zz", None),
        ("/with space", None),
        ("/line\nbreak", None),
        ("/tab\there", None),
        ("https://app.sendlo.app/a\r\nb", None),
        (" /billing", None),
        ("javascript:alert(1)", None),
        ("billing", None),
        ("/" + "a" * 600, None),
        (None, None),
        ("", None),
    ],
)
def test_safe_action_url(url, expected):
    assert safe_action_url(url, app_origin=APP) == expected


@pytest.mark.parametrize(
    "url,expected",
    [
        ("sendlo://billing", "sendlo://billing"),
        ("/usage", "sendlo://usage"),
        ("sendlo://instagram/automations?x=1", "sendlo://instagram/automations?x=1"),
        ("sendlo:///billing", None),
        ("sendlo://../x", None),
        ("exp://x", None),
        ("https://app.sendlo.app/billing", None),
        ("//evil", None),
        ("sendlo://bill\ning", None),
    ],
)
def test_safe_deep_link(url, expected):
    assert safe_deep_link(url) == expected


@pytest.mark.parametrize(
    "url,extra,expected",
    [
        ("/billing", (), f"{APP}/billing"),
        (f"{APP}/billing", (), f"{APP}/billing"),
        ("https://sendlo.app/pricing", (), None),
        ("https://sendlo.app/pricing", ("https://sendlo.app",), "https://sendlo.app/pricing"),
        ("mailto:x@y.z", (), None),
    ],
)
def test_safe_email_url(url, extra, expected):
    assert safe_email_url(url, app_origin=APP, extra_origins=extra) == expected


# ---------------------------------------------------------------- registration schema

def _request(**overrides) -> dict:
    body = {"platform": "IOS", "device_id": "4f0c8e3a-1b2c-4d5e-8f90-1234567890ab", "credential": {"device_token": IOS_TOKEN}}
    body.update(overrides)
    return body


def test_valid_ios_registration_normalises_the_token_and_keeps_the_environment():
    request = RegisterDeviceTokenRequest.model_validate(_request(apns_environment="production", app_version="1.0.1"))
    assert request.platform == Platform.IOS
    assert request.credential == {"device_token": IOS_TOKEN.lower()}
    assert request.apns_environment == "production"


def test_valid_android_and_web_registrations():
    RegisterDeviceTokenRequest.model_validate(
        _request(platform="ANDROID", credential={"registration_token": FCM_TOKEN})
    )
    RegisterDeviceTokenRequest.model_validate(
        _request(
            platform="WEB",
            credential={
                "endpoint": "https://fcm.googleapis.com/fcm/send/abc", "keys": {"p256dh": "BNc-x_1", "auth": "k9_"},
                "expirationTime": None,
            },
        )
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"platform": "WINDOWS_PHONE"},
        {"device_id": ""},
        {"device_id": "x" * 256},
        {"device_id": "has space"},
        {"device_id": "<script>"},
        {"credential": {"device_token": "abc"}},
        {"credential": {"device_token": "zz" * 32}},
        {"credential": {"device_token": IOS_TOKEN, "extra": "x"}},
        {"credential": {"registration_token": FCM_TOKEN}},  # Android token sent as IOS
        {"credential": {}},
        {"platform": "ANDROID", "credential": {"registration_token": "short"}},
        {"platform": "ANDROID", "credential": {"registration_token": "x" * 4097}},
        {"platform": "ANDROID", "credential": {"registration_token": "ExponentPushToken[abcdefghijklmnopqrstu]"}},
        {"platform": "ANDROID", "credential": {"registration_token": FCM_TOKEN}, "apns_environment": "sandbox"},
        {"platform": "WEB", "credential": {"endpoint": "https://internal.service/x", "keys": {"p256dh": "a", "auth": "b"}}},
        {"platform": "WEB", "credential": {"endpoint": "http://fcm.googleapis.com/x", "keys": {"p256dh": "a", "auth": "b"}}},
        {"platform": "WEB", "credential": {"endpoint": "https://fcm.googleapis.com.evil.io/x", "keys": {"p256dh": "a", "auth": "b"}}},
        {"platform": "WEB", "credential": {"endpoint": "https://fcm.googleapis.com:8443/x", "keys": {"p256dh": "a", "auth": "b"}}},
        {"apns_environment": "staging"},
        {"app_version": "1.0 beta"},
        {"unexpected": True},
    ],
)
def test_invalid_registrations_are_rejected(overrides):
    with pytest.raises(ValidationError):
        RegisterDeviceTokenRequest.model_validate(_request(**overrides))


def test_rejection_message_never_echoes_the_submitted_token():
    secret = "0123456789abcdef" * 3 + "zz"
    with pytest.raises(ValidationError) as excinfo:
        RegisterDeviceTokenRequest.model_validate(_request(credential={"device_token": secret}))
    messages = " ".join(e["msg"] for e in excinfo.value.errors())
    assert secret not in messages


# ---------------------------------------------------------------- token hash

def test_token_hash_rules():
    assert token_hash(Platform.IOS, {"device_token": IOS_TOKEN}) == hashlib.sha256(IOS_TOKEN.lower().encode()).hexdigest()
    assert token_hash(Platform.IOS, {"device_token": IOS_TOKEN}) == token_hash(Platform.IOS, {"device_token": IOS_TOKEN.lower()})
    assert token_hash(Platform.ANDROID, {"registration_token": FCM_TOKEN}) == hashlib.sha256(FCM_TOKEN.encode()).hexdigest()
    assert token_hash(Platform.WEB, {"endpoint": "https://e"}) == hashlib.sha256(b"https://e").hexdigest()
    assert token_hash(Platform.ANDROID, {}) is None

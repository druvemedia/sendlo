"""The Graph API version comes from one setting, for every WhatsApp call.

`.env` is not read here: a developer's file may still name an older version.
Meta is mocked; the answers follow the examples in Meta's documentation.
"""

import inspect
import json
import re
from pathlib import Path

import httpx
import pytest
import respx

from app.core.config import Settings
from app.services.whatsapp_client import TokenInfo, WhatsAppClient

_SERVICE = Path(__file__).resolve().parents[1]
_VARIABLE = "WHATSAPP_GRAPH_API_BASE_URL"
_V25, _V24 = "https://graph.facebook.com/v25.0", "https://graph.facebook.com/v24.0"
_APP = {"META_APP_ID": "111", "META_APP_SECRET": "app-secret"}


@pytest.fixture(autouse=True)
def _no_override(monkeypatch):
    monkeypatch.delenv(_VARIABLE, raising=False)


def _settings(**values) -> Settings:
    return Settings(_env_file=None, **values)


def test_the_default_version_is_v25():
    assert _settings().whatsapp_graph_api_base_url == _V25


@pytest.mark.parametrize("url", [_V24, "https://graph.facebook.com/v26.0"])
def test_the_environment_overrides_the_default(monkeypatch, url):
    monkeypatch.setenv(_VARIABLE, url)
    assert _settings().whatsapp_graph_api_base_url == url


def test_an_existing_env_file_overrides_the_default(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(f"{_VARIABLE}={_V24}\n")
    assert Settings(_env_file=env_file).whatsapp_graph_api_base_url == _V24


def test_instagrams_version_setting_is_independent(monkeypatch):
    monkeypatch.setenv("META_GRAPH_API_BASE_URL", "https://graph.instagram.com/v1.0")
    assert _settings().whatsapp_graph_api_base_url == _V25


def test_the_example_file_names_the_default_version():
    example = (_SERVICE / ".env.example").read_text(encoding="utf-8")
    assert re.findall(rf"^{_VARIABLE}=(.*)$", example, re.MULTILINE) == [_V25]


def test_only_the_setting_names_a_host_or_version():
    found = [
        (path.relative_to(_SERVICE).as_posix(), match)
        for path in sorted((_SERVICE / "app").rglob("*.py"))
        for match in re.findall(r"graph\.facebook\.com[\w./]*|/v\d+\.\d+", path.read_text(encoding="utf-8"))
    ]
    assert found == [("app/core/config.py", "graph.facebook.com/v25.0")]


# Every method that calls Meta: how to call it, the request it must make, Meta's documented answer, the parsed result.
_PHONE = {
    "verified_name": "Shop", "display_phone_number": "+1 555-010-0000", "quality_rating": "GREEN", "id": "10",
}
_SENT = {
    "messaging_product": "whatsapp",
    "contacts": [{"input": "15550100", "wa_id": "15550100"}],
    "messages": [{"id": "wamid.1", "message_status": "accepted"}],
}
_CALLS = {
    "get_phone_number_details": (
        {"access_token": "t", "phone_number_id": "10"},
        "GET", "/10", {"fields": "verified_name,display_phone_number,quality_rating"}, _PHONE, _PHONE,
    ),
    "send_text_message": (
        {"access_token": "t", "phone_number_id": "10", "to": "15550100", "body": "Hi"},
        "POST", "/10/messages", {}, _SENT, _SENT,
    ),
    "inspect_token": (
        {"access_token": "t"},
        "GET", "/debug_token", {"input_token": "t"},
        {"data": {
            "app_id": "111", "type": "SYSTEM_USER", "application": "Sendlo", "expires_at": 0, "is_valid": True,
            "issued_at": 1, "user_id": "9", "scopes": ["whatsapp_business_messaging"],
            "granular_scopes": [{"scope": "whatsapp_business_messaging", "target_ids": ["20"]}],
        }},
        TokenInfo(
            app_id="111", is_valid=True, scopes=frozenset({"whatsapp_business_messaging"}),
            limited_to={"whatsapp_business_messaging": frozenset({"20"})}, error_code=None,
        ),
    ),
    "waba_has_phone_number": (
        {"access_token": "t", "waba_id": "20", "phone_number_id": "10"},
        "GET", "/20/phone_numbers", {"fields": "id", "limit": "100"},
        {"data": [{"id": "10"}], "paging": {"cursors": {"before": "a", "after": "b"}}}, True,
    ),
    "is_app_subscribed": (
        {"access_token": "t", "waba_id": "20"},
        "GET", "/20/subscribed_apps", {},
        {"data": [{"whatsapp_business_api_data": {"id": "111", "name": "Sendlo", "link": "https://x.test"}}]}, True,
    ),
    "subscribe_app": (
        {"access_token": "t", "waba_id": "20"}, "POST", "/20/subscribed_apps", {}, {"success": True}, None,
    ),
    "unsubscribe_app": (
        {"access_token": "t", "waba_id": "20"}, "DELETE", "/20/subscribed_apps", {}, {"success": True}, None,
    ),
}


def test_every_method_that_calls_meta_is_covered_below():
    methods = {
        name for name, _ in inspect.getmembers(WhatsAppClient, inspect.iscoroutinefunction)
        if not name.startswith("_") and name != "close"
    }
    assert methods == set(_CALLS)


@pytest.mark.asyncio
@pytest.mark.parametrize("override", [None, _V24], ids=["default v25.0", "rollback v24.0"])
@pytest.mark.parametrize("name", _CALLS)
async def test_every_call_uses_the_configured_version_and_reads_the_answer(name, override):
    arguments, method, path, query, answer, expected = _CALLS[name]
    client = WhatsAppClient(_settings(**_APP, **({_VARIABLE: override} if override else {})))
    with respx.mock:  # any other URL fails the test
        route = respx.request(method, f"{override or _V25}{path}").mock(return_value=httpx.Response(200, json=answer))
        assert await getattr(client, name)(**arguments) == expected
    await client.close()

    assert route.call_count == 1
    request = route.calls.last.request
    assert dict(request.url.params) == query
    assert request.headers["Authorization"] == ("Bearer 111|app-secret" if name == "inspect_token" else "Bearer t")
    if name == "send_text_message":
        assert json.loads(request.content) == {
            "messaging_product": "whatsapp", "to": "15550100", "type": "text", "text": {"body": "Hi"},
        }
    else:
        assert request.content == b""


@pytest.mark.asyncio
async def test_the_next_page_is_requested_with_the_same_version():
    """Meta's `paging.next` is a complete URL; only its cursor is used."""
    pages = [
        {"data": [{"id": "1"}], "paging": {"cursors": {"after": "b"}, "next": "https://graph.facebook.com/v21.0/other"}},
        {"data": [{"id": "10"}], "paging": {"cursors": {"after": "c"}}},
    ]
    client = WhatsAppClient(_settings())
    with respx.mock:
        route = respx.get(f"{_V25}/20/phone_numbers").mock(side_effect=[httpx.Response(200, json=p) for p in pages])
        assert await client.waba_has_phone_number(access_token="t", waba_id="20", phone_number_id="10")
    await client.close()
    assert route.call_count == 2 and route.calls.last.request.url.params["after"] == "b"

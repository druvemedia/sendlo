"""The Graph API version comes from one setting, for every Instagram call.

`.env` is not read here: a developer's file may still name an older version.
Meta is mocked; the answers have the shape that this client reads.
"""

import inspect
import json
import re
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest
import respx

from app.core.config import Settings
from app.services.graph_client import InstagramGraphClient

_SERVICE = Path(__file__).resolve().parents[1]
_VARIABLE = "META_GRAPH_API_BASE_URL"
_HOST = "https://graph.instagram.com"
_V25, _V24 = f"{_HOST}/v25.0", f"{_HOST}/v24.0"
_APP = {"META_APP_ID": "111", "META_APP_SECRET": "app-secret", "META_REDIRECT_URI": "https://app.test/callback"}


@pytest.fixture(autouse=True)
def _no_override(monkeypatch):
    for name in Settings.model_fields.values():
        if name.alias and name.alias.startswith("META_"):
            monkeypatch.delenv(name.alias, raising=False)


def _settings(**values) -> Settings:
    return Settings(_env_file=None, **values)


def test_the_default_version_is_v25_on_the_instagram_login_host():
    assert _settings().meta_graph_api_base_url == _V25


@pytest.mark.parametrize("url", [_V24, f"{_HOST}/v26.0"])
def test_the_environment_overrides_the_default(monkeypatch, url):
    monkeypatch.setenv(_VARIABLE, url)
    assert _settings().meta_graph_api_base_url == url


def test_an_existing_env_file_overrides_the_default(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(f"{_VARIABLE}={_V24}\n")
    assert Settings(_env_file=env_file).meta_graph_api_base_url == _V24


def test_whatsapps_version_setting_is_independent(monkeypatch):
    monkeypatch.setenv("WHATSAPP_GRAPH_API_BASE_URL", "https://graph.facebook.com/v1.0")
    assert _settings().meta_graph_api_base_url == _V25


def test_the_example_file_names_the_default_version():
    example = (_SERVICE / ".env.example").read_text(encoding="utf-8")
    assert re.findall(rf"^{_VARIABLE}=(.*)$", example, re.MULTILINE) == [_V25]


def test_only_the_setting_names_a_version():
    """Comments are left out: config.py keeps the retired Facebook Login settings as one."""
    found = [
        (path.relative_to(_SERVICE).as_posix(), match)
        for path in sorted((_SERVICE / "app").rglob("*.py"))
        for line in path.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#")
        for match in re.findall(r"https?://graph\.[\w./]+|\bv\d+\.\d+\b", line)
    ]
    assert found == [("app/core/config.py", _V25), ("app/core/config.py", _HOST)]


@pytest.mark.parametrize("override", [None, _V24], ids=["default v25.0", "rollback v24.0"])
def test_the_authorization_url_has_no_version(override):
    client = InstagramGraphClient(_settings(**_APP, **({_VARIABLE: override} if override else {})))
    url = urlsplit(client.build_authorization_url(state="s"))
    assert f"{url.scheme}://{url.netloc}{url.path}" == "https://www.instagram.com/oauth/authorize"
    assert dict(parse_qsl(url.query)) == {
        "client_id": "111", "redirect_uri": "https://app.test/callback", "response_type": "code", "state": "s",
        "scope": "instagram_business_basic,instagram_business_manage_messages,instagram_business_manage_comments",
    }


# Every method that calls Meta: how to call it, the request it must make (`{base}` is the configured URL), its query,
# its JSON body, Meta's answer, the parsed result.
_BUTTONS = [{"type": "postback", "title": "Go", "payload": "P"}]
_SENT = {"recipient_id": "igsid", "message_id": "mid.1"}
_PROFILE = {
    "user_id": "10", "username": "shop", "account_type": "BUSINESS", "name": "Shop", "profile_picture_url": "https://x.test/p",
    "followers_count": 5, "media_count": 2, "biography": "Hi", "website": "https://x.test",
}
_MEDIA = {
    "data": [{"id": "30", "media_type": "VIDEO", "media_product_type": "REELS", "permalink": "https://x.test/r"}],
    "paging": {"cursors": {"after": "c2"}, "next": f"{_HOST}/v21.0/other"},
}
_REPLY = {"instagram_user_id": "10", "message": "Hi", "access_token": "t"}
_CALLS = {
    "exchange_code_for_short_lived_token": (
        {"code": "c"}, "POST", "https://api.instagram.com/oauth/access_token", {}, None,
        {"access_token": "short", "user_id": 10}, ("short", "10"),
    ),
    "exchange_for_long_lived_token": (
        {"short_lived_token": "short"}, "GET", f"{_HOST}/access_token",
        {"grant_type": "ig_exchange_token", "client_secret": "app-secret", "access_token": "short"}, None,
        {"access_token": "long", "token_type": "bearer", "expires_in": 5183944}, ("long", 5183944),
    ),
    "refresh_long_lived_token": (
        {"current_token": "long"}, "GET", f"{_HOST}/refresh_access_token",
        {"grant_type": "ig_refresh_token", "access_token": "long"}, None,
        {"access_token": "new", "token_type": "bearer", "expires_in": 5183944}, ("new", 5183944),
    ),
    "get_instagram_account_details": (
        {"access_token": "t"}, "GET", "{base}/me",
        {"access_token": "t", "fields": ",".join(_PROFILE)}, None, _PROFILE, _PROFILE,
    ),
    "get_user_follow_status": (
        {"instagram_scoped_id": "igsid", "access_token": "t"}, "GET", "{base}/igsid",
        {"access_token": "t", "fields": "is_user_follow_business"}, None,
        {"is_user_follow_business": True, "id": "igsid"}, {"is_user_follow_business": True, "id": "igsid"},
    ),
    "subscribe_account_webhooks": (
        {"access_token": "t"}, "POST", "{base}/me/subscribed_apps",
        {"access_token": "t", "subscribed_fields": "comments,messages,messaging_postbacks"}, None,
        {"success": True}, True,
    ),
    "unsubscribe_account_webhooks": (
        {"access_token": "t"}, "DELETE", "{base}/me/subscribed_apps", {"access_token": "t"}, None, {"success": True}, True,
    ),
    "send_dm": (
        {**_REPLY, "comment_id": "20"}, "POST", "{base}/10/messages", {"access_token": "t"},
        {"recipient": {"comment_id": "20"}, "message": {"text": "Hi"}}, _SENT, "mid.1",
    ),
    "send_message": (
        {**_REPLY, "recipient_id": "igsid", "buttons": _BUTTONS}, "POST", "{base}/10/messages", {"access_token": "t"},
        {"recipient": {"id": "igsid"}, "message": {"attachment": {
            "type": "template", "payload": {"template_type": "button", "text": "Hi", "buttons": _BUTTONS},
        }}}, _SENT, "mid.1",
    ),
    "reply_to_comment": (
        {"comment_id": "20", "message": "Thanks", "access_token": "t"}, "POST", "{base}/20/replies",
        {"access_token": "t", "message": "Thanks"}, None, {"id": "21"}, "21",
    ),
    "hide_comment": (
        {"comment_id": "20", "access_token": "t"}, "POST", "{base}/20", {"access_token": "t", "hide": "true"}, None,
        {"success": True}, True,
    ),
    "get_media": (
        {"access_token": "t", "after": "c1"}, "GET", "{base}/me/media",
        {"access_token": "t", "after": "c1", "limit": "25", "fields": (
            "id,caption,media_type,media_product_type,media_url,permalink,"
            "thumbnail_url,timestamp,like_count,comments_count"
        )}, None, _MEDIA, _MEDIA,
    ),
    "get_media_url_fields": (  # Meta may leave `media_url` out
        {"media_id": "30", "access_token": "t"}, "GET", "{base}/30",
        {"access_token": "t", "fields": "media_url,thumbnail_url"}, None,
        {"thumbnail_url": "https://x.test/t", "id": "30"}, {"thumbnail_url": "https://x.test/t", "id": "30"},
    ),
}


def test_every_method_that_calls_meta_is_covered_below():
    methods = {
        name for name, _ in inspect.getmembers(InstagramGraphClient, inspect.iscoroutinefunction)
        if not name.startswith("_") and name != "close"
    }
    assert methods == set(_CALLS)


@pytest.mark.asyncio
@pytest.mark.parametrize("override", [None, _V24], ids=["default v25.0", "rollback v24.0"])
@pytest.mark.parametrize("name", _CALLS)
async def test_every_call_uses_the_configured_version_and_reads_the_answer(name, override):
    arguments, method, url, query, body, answer, expected = _CALLS[name]
    client = InstagramGraphClient(_settings(**_APP, **({_VARIABLE: override} if override else {})))
    with respx.mock:  # any other URL fails the test
        route = respx.request(method, url.format(base=override or _V25)).mock(
            return_value=httpx.Response(200, json=answer)
        )
        assert await getattr(client, name)(**arguments) == expected
    await client.close()

    assert route.call_count == 1
    request = route.calls.last.request
    assert dict(request.url.params) == query
    if name == "exchange_code_for_short_lived_token":
        assert dict(parse_qsl(request.content.decode())) == {
            "client_id": "111", "client_secret": "app-secret", "grant_type": "authorization_code",
            "redirect_uri": "https://app.test/callback", "code": "c",
        }
    elif body is None:
        assert request.content == b""
    else:
        assert json.loads(request.content) == body

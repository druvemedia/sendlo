"""Tests for `InstagramGraphClient` against a mocked HTTP transport (`respx`),
not real Meta servers — there's no live Meta app/credentials available in
this environment. Verifies the client builds the requests Meta's documented
Instagram Login / Graph API v21.0 contract expects, and parses realistic
responses correctly.
"""

import json

import httpx
import pytest
import respx

from app.core.config import Settings
from app.services.follow_gate_prompter import DEFAULT_CONFIRM_BUTTON_TEXT, FOLLOW_GATE_CONFIRM_PAYLOAD
from app.services.graph_client import (
    InstagramGraphClient,
    MetaConsentRequiredError,
    MetaGraphRateLimitedError,
)
from sendlo_shared.exceptions import ExternalServiceException


def _make_client() -> InstagramGraphClient:
    # `Settings` fields use an `alias` (e.g. META_APP_ID) for env-var loading;
    # pydantic-settings only accepts kwargs by that alias unless
    # `populate_by_name` is set, so construct with the alias names here.
    settings = Settings(
        META_APP_ID="test-app-id",
        META_APP_SECRET="test-app-secret",
        META_REDIRECT_URI="http://localhost:8002/api/v1/oauth/callback",
        META_OAUTH_DIALOG_BASE_URL="https://www.instagram.com/oauth/authorize",
        META_TOKEN_EXCHANGE_BASE_URL="https://api.instagram.com",
        META_GRAPH_API_BASE_URL="https://graph.instagram.com/v21.0",
        META_GRAPH_API_HOST="https://graph.instagram.com",
    )
    return InstagramGraphClient(settings)


def test_build_authorization_url_includes_required_params():
    client = _make_client()
    url = client.build_authorization_url(state="abc123")

    assert url.startswith("https://www.instagram.com/oauth/authorize?")
    assert "client_id=test-app-id" in url
    assert "state=abc123" in url
    assert "response_type=code" in url


@pytest.mark.asyncio
@respx.mock
async def test_exchange_code_for_short_lived_token_returns_token_and_user_id():
    respx.post("https://api.instagram.com/oauth/access_token").mock(
        return_value=httpx.Response(
            200, json={"access_token": "short-lived-token", "user_id": 17841400000000000}
        )
    )
    client = _make_client()

    token, instagram_user_id = await client.exchange_code_for_short_lived_token(code="auth-code-123")

    assert token == "short-lived-token"
    assert instagram_user_id == "17841400000000000"
    request = respx.calls.last.request
    assert request.method == "POST"
    body = request.content.decode()
    assert "grant_type=authorization_code" in body
    assert "code=auth-code-123" in body
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_exchange_code_for_short_lived_token_raises_on_error():
    respx.post("https://api.instagram.com/oauth/access_token").mock(
        return_value=httpx.Response(400, json={"error_message": "Invalid authorization code"})
    )
    client = _make_client()

    with pytest.raises(ExternalServiceException):
        await client.exchange_code_for_short_lived_token(code="bad-code")
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_exchange_for_long_lived_token_returns_expiry():
    respx.get("https://graph.instagram.com/access_token").mock(
        return_value=httpx.Response(
            200, json={"access_token": "long-lived-token", "token_type": "bearer", "expires_in": 5184000}
        )
    )
    client = _make_client()

    token, expires_in = await client.exchange_for_long_lived_token(short_lived_token="short-lived-token")

    assert token == "long-lived-token"
    assert expires_in == 5184000
    request = respx.calls.last.request
    assert request.url.params["grant_type"] == "ig_exchange_token"
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_refresh_long_lived_token_returns_new_token():
    respx.get("https://graph.instagram.com/refresh_access_token").mock(
        return_value=httpx.Response(
            200, json={"access_token": "refreshed-token", "token_type": "bearer", "expires_in": 5184000}
        )
    )
    client = _make_client()

    token, expires_in = await client.refresh_long_lived_token(current_token="long-lived-token")

    assert token == "refreshed-token"
    assert expires_in == 5184000
    request = respx.calls.last.request
    assert request.url.params["grant_type"] == "ig_refresh_token"
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_get_instagram_account_details_uses_own_token():
    respx.get("https://graph.instagram.com/v21.0/me").mock(
        return_value=httpx.Response(
            200,
            json={
                "user_id": "ig-user-1",
                "username": "a_creator",
                "account_type": "BUSINESS",
                "name": "A Creator",
                "profile_picture_url": "https://example.com/pic.jpg",
                "followers_count": 42,
                "media_count": 7,
                "biography": "Hi I'm a creator",
                "website": "https://example.com",
            },
        )
    )
    client = _make_client()

    details = await client.get_instagram_account_details(access_token="ig-user-token")

    assert details["user_id"] == "ig-user-1"
    assert details["followers_count"] == 42
    assert details["profile_picture_url"] == "https://example.com/pic.jpg"
    request = respx.calls.last.request
    assert request.url.params["access_token"] == "ig-user-token"
    assert request.url.params["fields"] == (
        "user_id,username,account_type,name,profile_picture_url,"
        "followers_count,media_count,biography,website"
    )
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_subscribe_account_webhooks_success():
    respx.post("https://graph.instagram.com/v21.0/me/subscribed_apps").mock(
        return_value=httpx.Response(200, json={"success": True})
    )
    client = _make_client()

    result = await client.subscribe_account_webhooks(access_token="ig-user-token")

    assert result is True
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_unsubscribe_account_webhooks_success():
    respx.delete("https://graph.instagram.com/v21.0/me/subscribed_apps").mock(
        return_value=httpx.Response(200, json={"success": True})
    )
    client = _make_client()

    result = await client.unsubscribe_account_webhooks(access_token="ig-user-token")

    assert result is True
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_send_dm_uses_private_reply_shape():
    """DM delivery is Instagram's Private Reply API (`recipient:
    {"comment_id": ...}`, addressed at `/{instagram_user_id}/messages`) —
    NOT the generic messaging Send API (`recipient: {"id": <IGSID>}`),
    which only works after the recipient has themselves first DM'd the
    account and is what caused live 403s when this call used to be shaped
    that way.
    """
    respx.post("https://graph.instagram.com/v21.0/ig-user-1/messages").mock(
        return_value=httpx.Response(200, json={"message_id": "mid.123"})
    )
    client = _make_client()

    message_id = await client.send_dm(
        instagram_user_id="ig-user-1",
        comment_id="comment-abc",
        message="Here's your guide!",
        access_token="ig-user-token",
    )

    assert message_id == "mid.123"
    request = respx.calls.last.request
    assert json.loads(request.content) == {
        "recipient": {"comment_id": "comment-abc"},
        "message": {"text": "Here's your guide!"},
    }
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_send_dm_raises_external_service_exception_on_error():
    respx.post("https://graph.instagram.com/v21.0/ig-user-1/messages").mock(
        return_value=httpx.Response(400, json={"error": {"message": "Message not sent, recipient not available"}})
    )
    client = _make_client()

    with pytest.raises(ExternalServiceException):
        await client.send_dm(
            instagram_user_id="ig-user-1",
            comment_id="comment-abc",
            message="Here's your guide!",
            access_token="ig-user-token",
        )
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_send_message_uses_send_api_shape():
    """The regular Send API (`recipient: {"id": <IGSID>}`) — the opposite
    shape from `send_dm`'s Private Reply, used once a real conversation has
    opened (confirmed live: Meta rejects a second Private Reply against the
    same comment_id).
    """
    respx.post("https://graph.instagram.com/v21.0/ig-user-1/messages").mock(
        return_value=httpx.Response(200, json={"message_id": "mid.456"})
    )
    client = _make_client()

    message_id = await client.send_message(
        instagram_user_id="ig-user-1",
        recipient_id="fan-1",
        message="Welcome back!",
        access_token="ig-user-token",
    )

    assert message_id == "mid.456"
    request = respx.calls.last.request
    assert json.loads(request.content) == {
        "recipient": {"id": "fan-1"},
        "message": {"text": "Welcome back!"},
    }
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_send_message_raises_external_service_exception_on_error():
    respx.post("https://graph.instagram.com/v21.0/ig-user-1/messages").mock(
        return_value=httpx.Response(400, json={"error": {"message": "recipient not available"}})
    )
    client = _make_client()

    with pytest.raises(ExternalServiceException):
        await client.send_message(
            instagram_user_id="ig-user-1", recipient_id="fan-1", message="hi", access_token="ig-user-token"
        )
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_send_dm_with_buttons_sends_button_template():
    """Confirmed live (not just from docs, which claim this endpoint is
    text-only): a real Button Template sent via this exact Private Reply
    endpoint rendered correctly, and a real tap delivered a real
    `messaging_postbacks` webhook.
    """
    respx.post("https://graph.instagram.com/v21.0/ig-user-1/messages").mock(
        return_value=httpx.Response(200, json={"message_id": "mid.789"})
    )
    client = _make_client()
    buttons = [{"type": "postback", "title": "I've Followed You", "payload": "confirm_follow"}]

    message_id = await client.send_dm(
        instagram_user_id="ig-user-1",
        comment_id="comment-abc",
        message="Follow us to unlock your guide!",
        access_token="ig-user-token",
        buttons=buttons,
    )

    assert message_id == "mid.789"
    request = respx.calls.last.request
    assert json.loads(request.content) == {
        "recipient": {"comment_id": "comment-abc"},
        "message": {
            "attachment": {
                "type": "template",
                "payload": {
                    "template_type": "button",
                    "text": "Follow us to unlock your guide!",
                    "buttons": buttons,
                },
            }
        },
    }
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_send_message_with_buttons_sends_button_template():
    respx.post("https://graph.instagram.com/v21.0/ig-user-1/messages").mock(
        return_value=httpx.Response(200, json={"message_id": "mid.999"})
    )
    client = _make_client()
    buttons = [{"type": "web_url", "title": "Visit Website", "url": "https://sendlo.app"}]

    message_id = await client.send_message(
        instagram_user_id="ig-user-1",
        recipient_id="fan-1",
        message="Check this out!",
        access_token="ig-user-token",
        buttons=buttons,
    )

    assert message_id == "mid.999"
    request = respx.calls.last.request
    assert json.loads(request.content) == {
        "recipient": {"id": "fan-1"},
        "message": {
            "attachment": {
                "type": "template",
                "payload": {"template_type": "button", "text": "Check this out!", "buttons": buttons},
            }
        },
    }
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_send_dm_with_a_single_button_still_sends_button_template_not_plain_text():
    """Pins the exact real-world FOLLOW_GATE Confirm shape (one button,
    not two) at the actual HTTP-payload level - a Button Template is valid
    with as few as one button per Meta's own docs, and `_build_message_body`
    branches on "any buttons at all" (`if not buttons`), not on a minimum
    count, so this must render as a real interactive attachment, never as
    `{"text": ...}` plain text."""
    respx.post("https://graph.instagram.com/v21.0/ig-user-1/messages").mock(
        return_value=httpx.Response(200, json={"message_id": "mid.confirm"})
    )
    client = _make_client()
    buttons = [{"type": "postback", "title": DEFAULT_CONFIRM_BUTTON_TEXT, "payload": FOLLOW_GATE_CONFIRM_PAYLOAD}]

    await client.send_dm(
        instagram_user_id="ig-user-1",
        comment_id="comment-abc",
        message="Click below to get access!",
        access_token="ig-user-token",
        buttons=buttons,
    )

    request = respx.calls.last.request
    body = json.loads(request.content)
    assert "text" not in body["message"]  # never plain text once buttons are given
    assert body["message"] == {
        "attachment": {
            "type": "template",
            "payload": {"template_type": "button", "text": "Click below to get access!", "buttons": buttons},
        }
    }
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_reply_to_comment_posts_to_replies_edge():
    respx.post("https://graph.instagram.com/v21.0/comment-abc/replies").mock(
        return_value=httpx.Response(200, json={"id": "17873440459141029"})
    )
    client = _make_client()

    reply_id = await client.reply_to_comment(
        comment_id="comment-abc", message="Thanks for the comment!", access_token="ig-user-token"
    )

    assert reply_id == "17873440459141029"
    request = respx.calls.last.request
    assert request.url.params["message"] == "Thanks for the comment!"
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_reply_to_comment_raises_external_service_exception_on_error():
    respx.post("https://graph.instagram.com/v21.0/comment-abc/replies").mock(
        return_value=httpx.Response(400, json={"error": {"message": "Invalid comment_id"}})
    )
    client = _make_client()

    with pytest.raises(ExternalServiceException):
        await client.reply_to_comment(
            comment_id="comment-abc", message="Thanks!", access_token="ig-user-token"
        )
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_hide_comment_posts_hide_true():
    respx.post("https://graph.instagram.com/v21.0/comment-abc").mock(
        return_value=httpx.Response(200, json={"success": True})
    )
    client = _make_client()

    result = await client.hide_comment(comment_id="comment-abc", access_token="ig-user-token")

    assert result is True
    request = respx.calls.last.request
    assert request.url.params["hide"] == "true"
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_hide_comment_raises_external_service_exception_on_error():
    respx.post("https://graph.instagram.com/v21.0/comment-abc").mock(
        return_value=httpx.Response(400, json={"error": {"message": "Invalid comment_id"}})
    )
    client = _make_client()

    with pytest.raises(ExternalServiceException):
        await client.hide_comment(comment_id="comment-abc", access_token="ig-user-token")
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_graph_error_logging_captures_meta_error_fields_and_redacts_token(caplog):
    """The structured error log must surface Meta's own error.code/
    error_subcode/message/fbtrace_id (what Meta support asks for), and must
    never leak the access token into the logged URL or payload.
    """
    respx.post("https://graph.instagram.com/v21.0/ig-user-1/messages").mock(
        return_value=httpx.Response(
            403,
            json={
                "error": {
                    "message": "This message is sent outside of allowed window",
                    "type": "OAuthException",
                    "code": 200,
                    "error_subcode": 2207007,
                    "fbtrace_id": "AbCdEfGhIjK",
                }
            },
        )
    )
    client = _make_client()

    with caplog.at_level("ERROR", logger="instagram-service.graph_client"):
        with pytest.raises(ExternalServiceException):
            await client.send_dm(
                instagram_user_id="ig-user-1",
                comment_id="comment-abc",
                message="Here's your guide!",
                access_token="super-secret-token",
            )

    error_records = [r for r in caplog.records if r.getMessage() == "graph_api.error"]
    assert len(error_records) == 1
    graph_error = error_records[0].graph_error
    assert graph_error["status"] == 403
    assert graph_error["error_code"] == 200
    assert graph_error["error_subcode"] == 2207007
    assert graph_error["fbtrace_id"] == "AbCdEfGhIjK"
    assert "super-secret-token" not in graph_error["url"]
    assert "super-secret-token" not in str(graph_error["payload"])
    assert graph_error["payload"]["json_body"] == {
        "recipient": {"comment_id": "comment-abc"},
        "message": {"text": "Here's your guide!"},
    }
    assert graph_error["response"]["error"]["code"] == 200
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_exchange_for_long_lived_token_error_logging_redacts_client_secret(caplog):
    """Phase 0C Stage 2, P1 item 1: `exchange_for_long_lived_token` passes
    `client_secret` (the platform-wide Meta app secret, not a per-user
    token) as a query param via `_get`, so on failure it reaches
    `_log_graph_error` the same way `access_token` does — both the built
    request URL and the logged `payload.params` must redact it, not just
    `access_token`.
    """
    respx.get("https://graph.instagram.com/access_token").mock(
        return_value=httpx.Response(
            400,
            json={"error": {"message": "Invalid OAuth access token", "type": "OAuthException", "code": 190}},
        )
    )
    client = _make_client()

    with caplog.at_level("ERROR", logger="instagram-service.graph_client"):
        with pytest.raises(ExternalServiceException):
            await client.exchange_for_long_lived_token(short_lived_token="short-lived-token")

    error_records = [r for r in caplog.records if r.getMessage() == "graph_api.error"]
    assert len(error_records) == 1
    graph_error = error_records[0].graph_error
    assert "test-app-secret" not in graph_error["url"]
    assert "test-app-secret" not in str(graph_error["payload"])
    assert "short-lived-token" not in graph_error["url"]
    assert "short-lived-token" not in str(graph_error["payload"])
    assert graph_error["payload"]["params"]["client_secret"] == "<redacted>"
    assert graph_error["payload"]["params"]["access_token"] == "<redacted>"
    assert graph_error["payload"]["params"]["grant_type"] == "ig_exchange_token"
    assert graph_error["error_code"] == 190
    await client.close()


# ----------------------------------------------------------------------
# Follow verification (Follow to Get Link) — get_user_follow_status
# ----------------------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_get_user_follow_status_returns_the_raw_field():
    respx.get("https://graph.instagram.com/v21.0/igsid-123").mock(
        return_value=httpx.Response(200, json={"is_user_follow_business": True})
    )
    client = _make_client()

    data = await client.get_user_follow_status(instagram_scoped_id="igsid-123", access_token="tok")

    assert data == {"is_user_follow_business": True}
    request = respx.calls.last.request
    assert request.method == "GET"
    assert "fields=is_user_follow_business" in str(request.url)
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_get_user_follow_status_raises_consent_required_on_consent_error():
    respx.get("https://graph.instagram.com/v21.0/igsid-123").mock(
        return_value=httpx.Response(
            400,
            json={
                "error": {
                    "message": "User consent is required to access the user profile",
                    "type": "OAuthException",
                    "code": 10,
                }
            },
        )
    )
    client = _make_client()

    with pytest.raises(MetaConsentRequiredError):
        await client.get_user_follow_status(instagram_scoped_id="igsid-123", access_token="tok")
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_get_user_follow_status_raises_rate_limited_on_429():
    respx.get("https://graph.instagram.com/v21.0/igsid-123").mock(
        return_value=httpx.Response(429, json={"error": {"message": "Too many calls", "code": 4}})
    )
    client = _make_client()

    with pytest.raises(MetaGraphRateLimitedError):
        await client.get_user_follow_status(instagram_scoped_id="igsid-123", access_token="tok")
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_get_user_follow_status_raises_rate_limited_on_known_error_code_even_without_429_status():
    respx.get("https://graph.instagram.com/v21.0/igsid-123").mock(
        return_value=httpx.Response(400, json={"error": {"message": "Application limit reached", "code": 4}})
    )
    client = _make_client()

    with pytest.raises(MetaGraphRateLimitedError):
        await client.get_user_follow_status(instagram_scoped_id="igsid-123", access_token="tok")
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_get_user_follow_status_raises_generic_error_for_unrecognized_shape():
    respx.get("https://graph.instagram.com/v21.0/igsid-123").mock(
        return_value=httpx.Response(400, json={"error": {"message": "Invalid parameter", "code": 100}})
    )
    client = _make_client()

    with pytest.raises(ExternalServiceException) as exc_info:
        await client.get_user_follow_status(instagram_scoped_id="igsid-123", access_token="tok")
    assert not isinstance(exc_info.value, (MetaConsentRequiredError, MetaGraphRateLimitedError))
    await client.close()


# ----------------------------------------------------------------------
# Phase 0C, item #22: raised exception messages must carry only Meta's
# documented error.code/error.message fields (truncated), never the full
# raw response body — the shared exception handler logs `AppException.
# message` verbatim, so anything embedded here reaches the logs unfiltered.
# ----------------------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_generic_graph_request_error_message_is_sanitized_not_the_raw_body():
    """Covers `_post_json`'s `HTTPStatusError` branch (shared verbatim by
    `_get`/`_post`/`_delete` too — all four build the exception message the
    same way)."""
    huge_raw_body = {
        "error": {
            "message": "Message not sent, recipient not available",
            "code": 551,
            # Stands in for "whatever else a real error response might
            # contain" — must not leak through.
            "extra_noise": "x" * 5000,
        }
    }
    respx.post("https://graph.instagram.com/v21.0/ig-user-1/messages").mock(
        return_value=httpx.Response(400, json=huge_raw_body)
    )
    client = _make_client()

    with pytest.raises(ExternalServiceException) as exc_info:
        await client.send_dm(
            instagram_user_id="ig-user-1",
            comment_id="comment-abc",
            message="Here's your guide!",
            access_token="ig-user-token",
        )
    await client.close()

    message = str(exc_info.value)
    assert "Message not sent, recipient not available" in message
    assert "551" in message
    assert "x" * 5000 not in message
    assert len(message) < 500


@pytest.mark.asyncio
@respx.mock
async def test_follow_status_generic_error_message_is_sanitized_not_the_raw_body():
    """Covers `_classify_follow_status_error`'s fallback branch (unrecognized
    error shape -> generic `ExternalServiceException`)."""
    huge_raw_body = {
        "error": {
            "message": "Invalid parameter",
            "code": 100,
            "extra_noise": "x" * 5000,
        }
    }
    respx.get("https://graph.instagram.com/v21.0/igsid-123").mock(
        return_value=httpx.Response(400, json=huge_raw_body)
    )
    client = _make_client()

    with pytest.raises(ExternalServiceException) as exc_info:
        await client.get_user_follow_status(instagram_scoped_id="igsid-123", access_token="tok")
    await client.close()

    message = str(exc_info.value)
    assert "Invalid parameter" in message
    assert "100" in message
    assert "x" * 5000 not in message
    assert len(message) < 500


@pytest.mark.asyncio
@respx.mock
async def test_exchange_code_for_short_lived_token_error_message_is_sanitized_not_the_raw_body():
    huge_raw_body = {
        "error_message": "Invalid authorization code",
        "error": {"message": "Invalid authorization code", "code": 400, "extra_noise": "x" * 5000},
    }
    respx.post("https://api.instagram.com/oauth/access_token").mock(
        return_value=httpx.Response(400, json=huge_raw_body)
    )
    client = _make_client()

    with pytest.raises(ExternalServiceException) as exc_info:
        await client.exchange_code_for_short_lived_token(code="bad-code")
    await client.close()

    message = str(exc_info.value)
    assert "Invalid authorization code" in message
    assert "400" in message
    assert "x" * 5000 not in message
    assert len(message) < 500

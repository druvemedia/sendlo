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
from app.services.graph_client import InstagramGraphClient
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
            200, json={"user_id": "ig-user-1", "username": "a_creator", "account_type": "BUSINESS"}
        )
    )
    client = _make_client()

    details = await client.get_instagram_account_details(access_token="ig-user-token")

    assert details == {"user_id": "ig-user-1", "username": "a_creator", "account_type": "BUSINESS"}
    request = respx.calls.last.request
    assert request.url.params["access_token"] == "ig-user-token"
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
async def test_send_dm_returns_meta_message_id():
    respx.post("https://graph.instagram.com/v21.0/me/messages").mock(
        return_value=httpx.Response(200, json={"recipient_id": "fan-1", "message_id": "mid.123"})
    )
    client = _make_client()

    message_id = await client.send_dm(
        recipient_id="fan-1", message="Here's your guide!", access_token="ig-user-token"
    )

    assert message_id == "mid.123"
    request = respx.calls.last.request
    assert json.loads(request.content) == {"recipient": {"id": "fan-1"}, "message": {"text": "Here's your guide!"}}
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_send_dm_raises_external_service_exception_on_error():
    respx.post("https://graph.instagram.com/v21.0/me/messages").mock(
        return_value=httpx.Response(400, json={"error": {"message": "Message not sent, recipient not available"}})
    )
    client = _make_client()

    with pytest.raises(ExternalServiceException):
        await client.send_dm(
            recipient_id="fan-1", message="Here's your guide!", access_token="ig-user-token"
        )
    await client.close()

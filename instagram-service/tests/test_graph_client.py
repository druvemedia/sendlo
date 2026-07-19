"""Tests for `InstagramGraphClient` against a mocked HTTP transport (`respx`),
not real Meta servers — there's no live Meta app/credentials available in
this environment. Verifies the client builds the requests Meta's documented
Graph API v21.0 contract expects, and parses realistic responses correctly.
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
        META_GRAPH_API_BASE_URL="https://graph.facebook.com/v21.0",
        META_OAUTH_DIALOG_BASE_URL="https://www.facebook.com/v21.0/dialog/oauth",
    )
    return InstagramGraphClient(settings)


def test_build_authorization_url_includes_required_params():
    client = _make_client()
    url = client.build_authorization_url(state="abc123")

    assert url.startswith("https://www.facebook.com/v21.0/dialog/oauth?")
    assert "client_id=test-app-id" in url
    assert "state=abc123" in url
    assert "response_type=code" in url


@pytest.mark.asyncio
@respx.mock
async def test_exchange_code_for_short_lived_token():
    respx.get("https://graph.facebook.com/v21.0/oauth/access_token").mock(
        return_value=httpx.Response(200, json={"access_token": "short-lived-token", "token_type": "bearer"})
    )
    client = _make_client()

    token = await client.exchange_code_for_short_lived_token(code="auth-code-123")

    assert token == "short-lived-token"
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_exchange_for_long_lived_token_returns_expiry():
    respx.get("https://graph.facebook.com/v21.0/oauth/access_token").mock(
        return_value=httpx.Response(
            200, json={"access_token": "long-lived-token", "token_type": "bearer", "expires_in": 5184000}
        )
    )
    client = _make_client()

    token, expires_in = await client.exchange_for_long_lived_token(short_lived_token="short-lived-token")

    assert token == "long-lived-token"
    assert expires_in == 5184000
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_get_facebook_pages_returns_list():
    respx.get("https://graph.facebook.com/v21.0/me/accounts").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {"id": "page-1", "name": "Creator Page", "access_token": "page-token-1"},
                ]
            },
        )
    )
    client = _make_client()

    pages = await client.get_facebook_pages(user_access_token="long-lived-token")

    assert pages == [{"id": "page-1", "name": "Creator Page", "access_token": "page-token-1"}]
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_get_instagram_business_account_id_present():
    respx.get("https://graph.facebook.com/v21.0/page-1").mock(
        return_value=httpx.Response(200, json={"instagram_business_account": {"id": "ig-user-1"}})
    )
    client = _make_client()

    account_id = await client.get_instagram_business_account_id(
        page_id="page-1", page_access_token="page-token-1"
    )

    assert account_id == "ig-user-1"
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_get_instagram_business_account_id_absent():
    """A Facebook Page with no connected Instagram account."""
    respx.get("https://graph.facebook.com/v21.0/page-2").mock(return_value=httpx.Response(200, json={}))
    client = _make_client()

    account_id = await client.get_instagram_business_account_id(
        page_id="page-2", page_access_token="page-token-2"
    )

    assert account_id is None
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_subscribe_page_webhooks_success():
    respx.post("https://graph.facebook.com/v21.0/page-1/subscribed_apps").mock(
        return_value=httpx.Response(200, json={"success": True})
    )
    client = _make_client()

    result = await client.subscribe_page_webhooks(page_id="page-1", page_access_token="page-token-1")

    assert result is True
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_send_dm_returns_meta_message_id():
    respx.post("https://graph.facebook.com/v21.0/ig-user-1/messages").mock(
        return_value=httpx.Response(200, json={"recipient_id": "fan-1", "message_id": "mid.123"})
    )
    client = _make_client()

    message_id = await client.send_dm(
        instagram_user_id="ig-user-1",
        recipient_id="fan-1",
        message="Here's your guide!",
        page_access_token="page-token-1",
    )

    assert message_id == "mid.123"
    request = respx.calls.last.request
    assert json.loads(request.content) == {"recipient": {"id": "fan-1"}, "message": {"text": "Here's your guide!"}}
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_send_dm_raises_external_service_exception_on_error():
    respx.post("https://graph.facebook.com/v21.0/ig-user-1/messages").mock(
        return_value=httpx.Response(400, json={"error": {"message": "Message not sent, recipient not available"}})
    )
    client = _make_client()

    with pytest.raises(ExternalServiceException):
        await client.send_dm(
            instagram_user_id="ig-user-1",
            recipient_id="fan-1",
            message="Here's your guide!",
            page_access_token="page-token-1",
        )
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_graph_api_error_raises_external_service_exception():
    respx.get("https://graph.facebook.com/v21.0/oauth/access_token").mock(
        return_value=httpx.Response(400, json={"error": {"message": "Invalid authorization code"}})
    )
    client = _make_client()

    with pytest.raises(ExternalServiceException):
        await client.exchange_code_for_short_lived_token(code="bad-code")
    await client.close()

"""AI-COMMON-5: `ReviewServiceClient` — the peer-service HTTP transport for
Review Service's `GET /api/v1/internal/review/ai/providers/effective`.
Mocked HTTP (`respx`), no real network, no DB.

Proves the two contracts `remote_provider_config.RemoteProviderConfigCache`
relies on: (1) the request carries the expected bearer credential and path,
and (2) the client NEVER raises — it returns `None` on any failure (network
error, non-200, malformed JSON, wrong shape) and the raw provider list only
on a clean 200.
"""

from __future__ import annotations

import httpx
import pytest
import respx

from app.clients.review_service_client import ReviewServiceClient
from app.core.config import get_settings

pytestmark = pytest.mark.asyncio

_EFFECTIVE_URL = "http://review-service:8000/api/v1/internal/review/ai/providers/effective"


def _client(**overrides) -> ReviewServiceClient:
    settings = get_settings().model_copy(
        update={
            "review_service_url": "http://review-service:8000",
            "admin_service_credential": "test-shared-credential",
            "review_service_call_timeout_seconds": 5.0,
            **overrides,
        }
    )
    return ReviewServiceClient(settings=settings)


@respx.mock
async def test_get_effective_providers_sends_expected_request_and_parses_success():
    route = respx.get(_EFFECTIVE_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "providers": [
                        {"provider": "OPENAI", "model": "gpt-x", "enabled": True, "priority": 1},
                    ]
                }
            },
        )
    )
    result = await _client().get_effective_providers()

    assert result == [{"provider": "OPENAI", "model": "gpt-x", "enabled": True, "priority": 1}]
    sent = route.calls.last.request
    assert sent.headers["Authorization"] == "Bearer test-shared-credential"


@respx.mock
async def test_get_effective_providers_returns_none_on_non_200():
    respx.get(_EFFECTIVE_URL).mock(return_value=httpx.Response(401, json={"detail": "nope"}))
    assert await _client().get_effective_providers() is None


@respx.mock
async def test_get_effective_providers_returns_none_on_malformed_json():
    respx.get(_EFFECTIVE_URL).mock(return_value=httpx.Response(200, content=b"not json"))
    assert await _client().get_effective_providers() is None


@respx.mock
async def test_get_effective_providers_returns_none_when_providers_key_missing():
    respx.get(_EFFECTIVE_URL).mock(return_value=httpx.Response(200, json={"data": {}}))
    assert await _client().get_effective_providers() is None


@respx.mock
async def test_get_effective_providers_returns_none_when_providers_is_not_a_list():
    respx.get(_EFFECTIVE_URL).mock(
        return_value=httpx.Response(200, json={"data": {"providers": "not-a-list"}})
    )
    assert await _client().get_effective_providers() is None


@respx.mock
async def test_get_effective_providers_returns_none_on_connection_error():
    respx.get(_EFFECTIVE_URL).mock(side_effect=httpx.ConnectError("connection refused"))
    assert await _client().get_effective_providers() is None


@respx.mock
async def test_get_effective_providers_returns_none_on_timeout():
    respx.get(_EFFECTIVE_URL).mock(side_effect=httpx.ConnectTimeout("timed out"))
    assert await _client().get_effective_providers() is None


@respx.mock
async def test_get_effective_providers_returns_empty_list_when_chain_is_empty():
    respx.get(_EFFECTIVE_URL).mock(return_value=httpx.Response(200, json={"data": {"providers": []}}))
    assert await _client().get_effective_providers() == []


@respx.mock
async def test_get_effective_providers_never_sends_a_local_api_key():
    """The request to Review Service must carry only the shared internal
    service credential — never a provider API key (config vs. credential
    separation is enforced by never having a key to send in the first
    place at this layer)."""
    route = respx.get(_EFFECTIVE_URL).mock(return_value=httpx.Response(200, json={"data": {"providers": []}}))
    await _client().get_effective_providers()
    sent_headers = {k.lower(): v for k, v in route.calls.last.request.headers.items()}
    assert "x-api-key" not in sent_headers
    assert "gmb_openai_api_key" not in str(sent_headers)


# ----------------------------------------------------------------------
# AI-COMMON-6: the shared internal credential must never reach logs, on
# either the success or every failure path this client has.
# ----------------------------------------------------------------------
_SECRET = "test-shared-credential-should-never-be-logged"


@respx.mock
async def test_credential_never_logged_on_success(caplog):
    respx.get(_EFFECTIVE_URL).mock(return_value=httpx.Response(200, json={"data": {"providers": []}}))
    with caplog.at_level("DEBUG"):
        await _client(admin_service_credential=_SECRET).get_effective_providers()
    assert _SECRET not in caplog.text


@respx.mock
async def test_credential_never_logged_on_non_200(caplog):
    respx.get(_EFFECTIVE_URL).mock(return_value=httpx.Response(401, json={"detail": "nope"}))
    with caplog.at_level("DEBUG"):
        await _client(admin_service_credential=_SECRET).get_effective_providers()
    assert _SECRET not in caplog.text


@respx.mock
async def test_credential_never_logged_on_connection_error(caplog):
    respx.get(_EFFECTIVE_URL).mock(side_effect=httpx.ConnectError("connection refused"))
    with caplog.at_level("DEBUG"):
        await _client(admin_service_credential=_SECRET).get_effective_providers()
    assert _SECRET not in caplog.text


@respx.mock
async def test_credential_never_logged_on_malformed_response(caplog):
    respx.get(_EFFECTIVE_URL).mock(return_value=httpx.Response(200, content=b"not json"))
    with caplog.at_level("DEBUG"):
        await _client(admin_service_credential=_SECRET).get_effective_providers()
    assert _SECRET not in caplog.text

"""OAuth token endpoint (`exchange_code_for_tokens` / `refresh_access_token`)
against a mocked HTTP transport (`respx`) — never a real Google server.

Covers the incident shape (Google's RFC 6749 §5.2 error envelope, previously
reported as "unexpected response shape"), the classification every caller
relies on (dead grant vs. configuration vs. transient vs. malformed), the
request shape per grant type, and that no credential reaches a message or a
log record. All credentials below are synthetic.
"""

from __future__ import annotations

import json
import logging
from urllib.parse import parse_qs

import httpx
import pytest
import respx

from app.core.config import Settings
from app.services.google_client import (
    GoogleBusinessProfileClient,
    GoogleOAuthConfigurationError,
    GoogleOAuthError,
    GoogleOAuthGrantInvalidError,
    GoogleOAuthMalformedResponseError,
    GoogleOAuthTransientError,
    _safe_google_error_detail,
)
from sendlo_shared.exceptions import ExternalServiceException

pytestmark = pytest.mark.asyncio

TOKEN_URL = "https://oauth2.googleapis.com/token"
CLIENT_ID = "synthetic-client.apps.googleusercontent.com"
CLIENT_SECRET = "GOCSPX-SYNTHETIC-CLIENT-SECRET"
REDIRECT_URI = "https://api.example.test/api/v1/gmb/oauth/callback"
AUTH_CODE = "4/0SYNTHETIC-AUTH-CODE"
REFRESH_TOKEN = "1//0SYNTHETIC-REFRESH-TOKEN"
ACCESS_TOKEN = "ya29.SYNTHETIC-ACCESS-TOKEN"
ROTATED_REFRESH_TOKEN = "1//0SYNTHETIC-ROTATED-REFRESH"
CREDENTIALS = (CLIENT_SECRET, AUTH_CODE, REFRESH_TOKEN, ACCESS_TOKEN, ROTATED_REFRESH_TOKEN)


def _client() -> GoogleBusinessProfileClient:
    settings = Settings(
        GMB_OAUTH_TOKEN_URL=TOKEN_URL,
        GMB_CLIENT_ID=CLIENT_ID,
        GMB_CLIENT_SECRET=CLIENT_SECRET,
        GMB_REDIRECT_URI=REDIRECT_URI,
    )
    return GoogleBusinessProfileClient(settings)


def _form(request: httpx.Request) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}


def _record_text(record: logging.LogRecord) -> str:
    """Everything a log handler could emit for this record: message, args and
    every `extra` attribute."""
    return json.dumps({k: v for k, v in record.__dict__.items()}, default=str)


def _assert_no_credentials(text: str) -> None:
    for secret in CREDENTIALS:
        assert secret not in text, f"credential leaked: {secret[:8]}..."


def _assert_client_safe(message: str) -> None:
    """A client-facing message: no credential AND no endpoint URL (internal
    structured logs may name the token endpoint; messages may not)."""
    _assert_no_credentials(message)
    assert "oauth2.googleapis.com" not in message and "http" not in message.lower()


async def _call(grant: str):
    client = _client()
    if grant == "authorization_code":
        return await client.exchange_code_for_tokens(code=AUTH_CODE)
    return await client.refresh_access_token(refresh_token=REFRESH_TOKEN)


# ----------------------------------------------------------------------
# Success — request shape per grant
# ----------------------------------------------------------------------
@respx.mock
async def test_authorization_code_exchange_success_request_shape_and_response(caplog):
    route = respx.post(TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": ACCESS_TOKEN,
                "expires_in": 3599,
                "refresh_token": REFRESH_TOKEN,
                "refresh_token_expires_in": 604799,
                "scope": "openid email https://www.googleapis.com/auth/business.manage",
                "token_type": "Bearer",
            },
        )
    )
    caplog.set_level(logging.DEBUG, logger="gmb-service.google_client")

    body = await _client().exchange_code_for_tokens(code=AUTH_CODE)

    assert body["access_token"] == ACCESS_TOKEN and body["refresh_token"] == REFRESH_TOKEN
    request = route.calls.last.request
    assert request.method == "POST"
    assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    assert _form(request) == {
        "code": AUTH_CODE,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "redirect_uri": REDIRECT_URI,
        "grant_type": "authorization_code",
    }
    issued = [r for r in caplog.records if r.getMessage() == "google_oauth.token_issued"]
    assert len(issued) == 1 and issued[0].levelno == logging.INFO
    assert issued[0].refresh_token_expires_in == 604799
    assert issued[0].has_refresh_token is True and issued[0].grant_type == "authorization_code"
    for record in caplog.records:
        _assert_no_credentials(_record_text(record))


@respx.mock
async def test_refresh_token_exchange_success_request_shape():
    route = respx.post(TOKEN_URL).mock(
        return_value=httpx.Response(200, json={"access_token": ACCESS_TOKEN, "expires_in": 3599, "token_type": "Bearer"})
    )

    body = await _client().refresh_access_token(refresh_token=REFRESH_TOKEN)

    assert body == {"access_token": ACCESS_TOKEN, "expires_in": 3599, "token_type": "Bearer"}
    request = route.calls.last.request
    assert request.method == "POST"
    assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    # The refresh grant must not send an authorization code or redirect_uri.
    assert _form(request) == {
        "refresh_token": REFRESH_TOKEN,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "grant_type": "refresh_token",
    }


@respx.mock
async def test_refresh_passes_a_rotated_refresh_token_through():
    respx.post(TOKEN_URL).mock(
        return_value=httpx.Response(
            200, json={"access_token": ACCESS_TOKEN, "expires_in": 3599, "refresh_token": ROTATED_REFRESH_TOKEN}
        )
    )
    body = await _client().refresh_access_token(refresh_token=REFRESH_TOKEN)
    assert body["refresh_token"] == ROTATED_REFRESH_TOKEN


# ----------------------------------------------------------------------
# invalid_grant — the incident
# ----------------------------------------------------------------------
@respx.mock
async def test_refresh_invalid_grant_is_typed_409_with_google_detail_preserved_internally(caplog):
    """The exact production response behind request 1a03b61d-...: previously a
    502 'unexpected response shape' with `error_description` dropped."""
    respx.post(TOKEN_URL).mock(
        return_value=httpx.Response(
            400, json={"error": "invalid_grant", "error_description": "Token has been expired or revoked."}
        )
    )
    caplog.set_level(logging.DEBUG, logger="gmb-service.google_client")

    with pytest.raises(GoogleOAuthGrantInvalidError) as exc_info:
        await _client().refresh_access_token(refresh_token=REFRESH_TOKEN)

    exc = exc_info.value
    assert isinstance(exc, ExternalServiceException)  # existing `except` clauses still match
    assert exc.status_code == 409 and exc.error_code == "GOOGLE_AUTH_FAILED"
    assert exc.errors == [{"code": "GOOGLE_AUTH_FAILED", "message": exc.message, "reason": "GOOGLE_AUTH_FAILED"}]
    assert "Reconnect the Google account" in exc.message
    assert "unexpected response shape" not in exc.message
    assert exc.oauth_error == "invalid_grant"
    assert exc.oauth_error_description == "Token has been expired or revoked."
    assert exc.grant_type == "refresh_token" and exc.http_status == 400
    _assert_client_safe(exc.message)
    assert "http" not in exc.message.lower()

    errors = [r for r in caplog.records if r.getMessage() == "google_oauth.token_error"]
    assert len(errors) == 1
    assert errors[0].oauth_error == "invalid_grant"
    assert errors[0].oauth_error_description == "Token has been expired or revoked."
    assert errors[0].oauth_category == "grant_invalid"
    for record in caplog.records:
        _assert_no_credentials(_record_text(record))


@respx.mock
async def test_authorization_code_invalid_grant_is_typed_but_says_start_again():
    respx.post(TOKEN_URL).mock(
        return_value=httpx.Response(400, json={"error": "invalid_grant", "error_description": "Malformed auth code."})
    )
    with pytest.raises(GoogleOAuthGrantInvalidError) as exc_info:
        await _client().exchange_code_for_tokens(code=AUTH_CODE)
    assert exc_info.value.grant_type == "authorization_code"
    assert "Start connecting" in exc_info.value.message
    _assert_client_safe(exc_info.value.message)


@respx.mock
async def test_invalid_grant_error_subtype_is_captured():
    respx.post(TOKEN_URL).mock(
        return_value=httpx.Response(
            400,
            json={"error": "invalid_grant", "error_description": "reauth related error (invalid_rapt)", "error_subtype": "invalid_rapt"},
        )
    )
    with pytest.raises(GoogleOAuthGrantInvalidError) as exc_info:
        await _client().refresh_access_token(refresh_token=REFRESH_TOKEN)
    assert exc_info.value.oauth_error_subtype == "invalid_rapt"


# ----------------------------------------------------------------------
# Configuration errors — never treated as invalid_grant
# ----------------------------------------------------------------------
@respx.mock
@pytest.mark.parametrize("grant", ["authorization_code", "refresh_token"])
@pytest.mark.parametrize(
    ("status", "error"),
    [
        (401, "invalid_client"),
        (400, "invalid_client"),
        (400, "unauthorized_client"),
        (400, "redirect_uri_mismatch"),
        (400, "invalid_request"),
        (400, "invalid_scope"),
        (400, "unsupported_grant_type"),
        (400, "some_future_error_code"),
    ],
)
async def test_configuration_errors_stay_502_and_are_not_grant_invalid(grant, status, error, caplog):
    respx.post(TOKEN_URL).mock(
        return_value=httpx.Response(status, json={"error": error, "error_description": "The OAuth client was not found."})
    )
    caplog.set_level(logging.DEBUG, logger="gmb-service.google_client")

    with pytest.raises(GoogleOAuthConfigurationError) as exc_info:
        await _call(grant)

    exc = exc_info.value
    assert not isinstance(exc, GoogleOAuthGrantInvalidError)
    assert exc.status_code == 502 and exc.error_code == "EXTERNAL_SERVICE_ERROR"
    assert exc.oauth_error == error and exc.http_status == status
    assert "configuration" in exc.message
    _assert_client_safe(exc.message)
    [record] = [r for r in caplog.records if r.getMessage() == "google_oauth.token_error"]
    assert record.levelno == logging.ERROR  # Sendlo must act on it


# ----------------------------------------------------------------------
# Transient — 5xx, 429, timeout, network
# ----------------------------------------------------------------------
@respx.mock
@pytest.mark.parametrize("grant", ["authorization_code", "refresh_token"])
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, json={"error": "internal_failure"}),
        httpx.Response(502, text="<html>Bad Gateway</html>"),
        httpx.Response(503, json={"error": "backend_error", "error_description": "Backend Error"}),
        httpx.Response(429, json={"error": "rate_limit_exceeded"}),
    ],
    ids=["500", "502-html", "503", "429"],
)
async def test_server_errors_are_transient_502(grant, response):
    respx.post(TOKEN_URL).mock(return_value=response)
    with pytest.raises(GoogleOAuthTransientError) as exc_info:
        await _call(grant)
    assert exc_info.value.status_code == 502
    assert not isinstance(exc_info.value, GoogleOAuthGrantInvalidError)
    _assert_client_safe(exc_info.value.message)


@respx.mock
@pytest.mark.parametrize("grant", ["authorization_code", "refresh_token"])
@pytest.mark.parametrize(
    "error",
    [httpx.ReadTimeout("timed out"), httpx.ConnectTimeout("timed out"), httpx.ConnectError("connection refused")],
    ids=["read-timeout", "connect-timeout", "connect-error"],
)
async def test_timeouts_and_network_errors_are_transient_502(grant, error):
    respx.post(TOKEN_URL).mock(side_effect=error)
    with pytest.raises(GoogleOAuthTransientError) as exc_info:
        await _call(grant)
    assert exc_info.value.status_code == 502
    assert "oauth2.googleapis.com" not in exc_info.value.message


# ----------------------------------------------------------------------
# Malformed responses
# ----------------------------------------------------------------------
@respx.mock
@pytest.mark.parametrize("grant", ["authorization_code", "refresh_token"])
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="not json"),
        httpx.Response(200, json=["access_token"]),
        httpx.Response(200, json={"expires_in": 3599}),
        httpx.Response(200, json={"access_token": "", "expires_in": 3599}),
        httpx.Response(200, json={"access_token": 12345}),
        httpx.Response(200, json={"access_token": ACCESS_TOKEN, "expires_in": "soon"}),
        httpx.Response(200, json={"access_token": ACCESS_TOKEN, "refresh_token": ""}),
        httpx.Response(400, text="<html>Bad Request</html>"),
        httpx.Response(400, json={"error": {"code": 400, "message": "not the oauth envelope"}}),
    ],
    ids=[
        "non-json", "json-list", "missing-access-token", "empty-access-token", "non-string-access-token",
        "bad-expires-in", "empty-refresh-token", "html-400", "object-error-400",
    ],
)
async def test_malformed_responses_are_502_and_never_leak_the_body(grant, response, caplog):
    respx.post(TOKEN_URL).mock(return_value=response)
    caplog.set_level(logging.DEBUG, logger="gmb-service.google_client")
    with pytest.raises(GoogleOAuthMalformedResponseError) as exc_info:
        await _call(grant)
    assert exc_info.value.status_code == 502
    assert not isinstance(exc_info.value, GoogleOAuthGrantInvalidError)
    _assert_client_safe(exc_info.value.message)
    for record in caplog.records:
        _assert_no_credentials(_record_text(record))


# ----------------------------------------------------------------------
# Sanitization
# ----------------------------------------------------------------------
@respx.mock
async def test_credential_shaped_text_in_error_description_is_redacted_before_logging(caplog):
    respx.post(TOKEN_URL).mock(
        return_value=httpx.Response(
            400,
            json={
                "error": "invalid_grant",
                "error_description": f"bad token {REFRESH_TOKEN} and {ACCESS_TOKEN} for code {AUTH_CODE}\n\x00secret {CLIENT_SECRET}",
            },
        )
    )
    caplog.set_level(logging.DEBUG, logger="gmb-service.google_client")
    with pytest.raises(GoogleOAuthGrantInvalidError) as exc_info:
        await _client().refresh_access_token(refresh_token=REFRESH_TOKEN)
    description = exc_info.value.oauth_error_description
    assert description.startswith("bad token <redacted>")
    _assert_no_credentials(description)
    assert "\n" not in description and "\x00" not in description
    for record in caplog.records:
        _assert_no_credentials(_record_text(record))


@respx.mock
async def test_overlong_error_description_is_truncated():
    respx.post(TOKEN_URL).mock(
        return_value=httpx.Response(400, json={"error": "invalid_grant", "error_description": "x" * 5000})
    )
    with pytest.raises(GoogleOAuthGrantInvalidError) as exc_info:
        await _client().refresh_access_token(refresh_token=REFRESH_TOKEN)
    assert len(exc_info.value.oauth_error_description) == 200


@respx.mock
async def test_every_failure_message_is_one_of_the_fixed_client_safe_messages():
    outcomes = [
        httpx.Response(400, json={"error": "invalid_grant"}),
        httpx.Response(401, json={"error": "invalid_client"}),
        httpx.Response(503, json={"error": "backend_error"}),
        httpx.Response(200, text="nope"),
    ]
    messages = set()
    for response in outcomes:
        respx.post(TOKEN_URL).mock(return_value=response)
        with pytest.raises(GoogleOAuthError) as exc_info:
            await _client().refresh_access_token(refresh_token=REFRESH_TOKEN)
        messages.add(exc_info.value.message)
    assert len(messages) == 4
    for message in messages:
        assert "http" not in message.lower() and "status=" not in message
        _assert_client_safe(message)


async def test_safe_detail_recognises_the_oauth_envelope_instead_of_unexpected_shape():
    response = httpx.Response(400, json={"error": "invalid_grant", "error_description": "Token has been expired or revoked."})
    assert _safe_google_error_detail(response) == "invalid_grant"


async def test_safe_detail_keeps_the_business_profile_envelope_unchanged():
    response = httpx.Response(403, json={"error": {"code": 403, "message": "The caller does not have permission"}})
    assert _safe_google_error_detail(response) == "403: The caller does not have permission"


async def test_log_error_records_oauth_code_and_description_for_the_revoke_endpoint(caplog):
    caplog.set_level(logging.DEBUG, logger="gmb-service.google_client")
    response = httpx.Response(400, json={"error": "invalid_token", "error_description": "Token expired or revoked"})
    _client()._log_error(url="https://oauth2.googleapis.com/revoke", response=response)
    [record] = [r for r in caplog.records if r.getMessage() == "google_api.error"]
    assert record.google_error["code"] == "invalid_token"
    assert record.google_error["message"] == "Token expired or revoked"

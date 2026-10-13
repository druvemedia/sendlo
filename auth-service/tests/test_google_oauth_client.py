"""Tests for `GoogleOAuthClient` — no live Google app/credentials in this
environment, so the token-exchange HTTP call is `respx`-mocked (same
pattern as `InstagramGraphClient`'s Meta calls) and the JWKS *fetch* is
stubbed with a locally generated RSA keypair, while the actual
signature/audience/issuer/expiration verification in `_verify_id_token`
runs for real against a token we sign ourselves with that keypair's
private half.
"""

import time

import httpx
import jwt as pyjwt
import pytest
import respx
from cryptography.hazmat.primitives.asymmetric import rsa

from app.core.config import Settings
from app.services.google_oauth_client import GoogleOAuthClient
from sendlo_shared.exceptions import ExternalServiceException, UnauthorizedException

_PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PUBLIC_KEY = _PRIVATE_KEY.public_key()

_CLIENT_ID = "test-google-client-id"
_TOKEN_URL = "https://oauth2.googleapis.com/token"


class _StubSigningKey:
    def __init__(self, key):
        self.key = key


class _StubJwksClient:
    """Stands in for `jwt.PyJWKClient` — skips the real JWKS HTTP fetch
    (which uses `urllib`, not `httpx`, so `respx` can't intercept it) while
    the caller's `jwt.decode(...)` still does real signature verification
    against this key.
    """

    def get_signing_key_from_jwt(self, token: str) -> _StubSigningKey:
        return _StubSigningKey(_PUBLIC_KEY)


def _make_client() -> GoogleOAuthClient:
    settings = Settings(
        GOOGLE_CLIENT_ID=_CLIENT_ID,
        GOOGLE_CLIENT_SECRET="test-secret",
        GOOGLE_REDIRECT_URI="http://localhost:8000/callback",
    )
    return GoogleOAuthClient(settings, jwks_client=_StubJwksClient())


def _sign_id_token(**overrides) -> str:
    now = int(time.time())
    claims = {
        "iss": "https://accounts.google.com",
        "aud": _CLIENT_ID,
        "sub": "google-user-123",
        "email": "creator@example.com",
        "email_verified": True,
        "name": "Ada Creator",
        "iat": now,
        "exp": now + 3600,
    }
    claims.update(overrides)
    return pyjwt.encode(claims, _PRIVATE_KEY, algorithm="RS256")


def _mock_token_endpoint(id_token: str):
    return respx.post(_TOKEN_URL).mock(
        return_value=httpx.Response(200, json={"id_token": id_token, "access_token": "ignored"})
    )


@pytest.mark.asyncio
@respx.mock
async def test_exchange_code_returns_profile_for_valid_token():
    _mock_token_endpoint(_sign_id_token())
    client = _make_client()

    profile = await client.exchange_code(code="auth-code-123")

    assert profile.sub == "google-user-123"
    assert profile.email == "creator@example.com"
    assert profile.email_verified is True
    assert profile.name == "Ada Creator"
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_exchange_code_extracts_picture_claim():
    _mock_token_endpoint(_sign_id_token(picture="https://lh3.googleusercontent.com/a/photo.jpg"))
    client = _make_client()

    profile = await client.exchange_code(code="auth-code-123")

    assert profile.picture == "https://lh3.googleusercontent.com/a/photo.jpg"
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_exchange_code_picture_is_none_when_absent():
    """Not every Google account has a picture set — must not raise or
    default to some placeholder."""
    _mock_token_endpoint(_sign_id_token())
    client = _make_client()

    profile = await client.exchange_code(code="auth-code-123")

    assert profile.picture is None
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_exchange_code_passes_through_unverified_email_claim():
    """Google's own `email_verified: false` must not be upgraded to true —
    some Workspace/G Suite accounts genuinely have this.
    """
    _mock_token_endpoint(_sign_id_token(email_verified=False))
    client = _make_client()

    profile = await client.exchange_code(code="auth-code-123")

    assert profile.email_verified is False
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_wrong_audience_is_rejected():
    _mock_token_endpoint(_sign_id_token(aud="some-other-client-id"))
    client = _make_client()

    with pytest.raises(UnauthorizedException):
        await client.exchange_code(code="auth-code-123")
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_wrong_issuer_is_rejected():
    _mock_token_endpoint(_sign_id_token(iss="https://not-google.example.com"))
    client = _make_client()

    with pytest.raises(UnauthorizedException):
        await client.exchange_code(code="auth-code-123")
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_alternate_valid_issuer_form_is_accepted():
    """Google documents both "https://accounts.google.com" and
    "accounts.google.com" as valid issuer values.
    """
    _mock_token_endpoint(_sign_id_token(iss="accounts.google.com"))
    client = _make_client()

    profile = await client.exchange_code(code="auth-code-123")
    assert profile.sub == "google-user-123"
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_expired_token_is_rejected():
    now = int(time.time())
    _mock_token_endpoint(_sign_id_token(iat=now - 7200, exp=now - 3600))
    client = _make_client()

    with pytest.raises(UnauthorizedException):
        await client.exchange_code(code="auth-code-123")
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_token_endpoint_error_raises_external_service_exception():
    respx.post(_TOKEN_URL).mock(
        return_value=httpx.Response(400, json={"error": "invalid_grant"})
    )
    client = _make_client()

    with pytest.raises(ExternalServiceException):
        await client.exchange_code(code="bad-code")
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_token_endpoint_error_message_is_sanitized_not_the_raw_body():
    """Phase 0C Stage 3, item 3: the exception message must carry Google's
    documented error/error_description fields and the HTTP status, never
    the full raw response body (which could be arbitrarily large or, in
    principle, echo back request parameters)."""
    huge_raw_body = {
        "error": "invalid_grant",
        "error_description": "Malformed auth code.",
        # A field Google's docs don't define, standing in for "whatever
        # else a real error response might contain" — must not leak through.
        "extra_noise": "x" * 5000,
    }
    respx.post(_TOKEN_URL).mock(return_value=httpx.Response(400, json=huge_raw_body))
    client = _make_client()

    with pytest.raises(ExternalServiceException) as excinfo:
        await client.exchange_code(code="bad-code")
    await client.close()

    message = str(excinfo.value)
    assert "invalid_grant" in message
    assert "Malformed auth code." in message
    assert "400" in message
    assert "x" * 5000 not in message
    assert len(message) < 500


@pytest.mark.asyncio
@respx.mock
async def test_missing_id_token_in_response_raises_external_service_exception():
    respx.post(_TOKEN_URL).mock(return_value=httpx.Response(200, json={"access_token": "no-id-token-here"}))
    client = _make_client()

    with pytest.raises(ExternalServiceException):
        await client.exchange_code(code="auth-code-123")
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_exchange_code_includes_code_verifier_when_provided():
    """Mobile PKCE: code_verifier must reach Google's token endpoint."""
    route = _mock_token_endpoint(_sign_id_token())
    client = _make_client()

    await client.exchange_code(code="auth-code-123", code_verifier="pkce-verifier-abc")

    sent_body = route.calls.last.request.content.decode()
    assert "code_verifier=pkce-verifier-abc" in sent_body
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_exchange_code_omits_code_verifier_when_absent():
    """Regression guard: the web flow (no code_verifier) must produce a
    byte-identical request to Google as it did before PKCE support existed.
    """
    route = _mock_token_endpoint(_sign_id_token())
    client = _make_client()

    await client.exchange_code(code="auth-code-123")

    sent_body = route.calls.last.request.content.decode()
    assert "code_verifier" not in sent_body
    await client.close()


# ------------------------------------------------------------------
# Strict `email_verified` parsing (Google account-linking security fix)
# ------------------------------------------------------------------
@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(
    ("claim", "expected"),
    [(True, True), ("true", True), ("TRUE", True), (False, False), ("false", False), ("", False), (1, False)],
)
async def test_email_verified_claim_is_parsed_strictly(claim, expected):
    """`bool("false")` is True — the old `bool(...)` coercion would have
    reported a string "false" as verified. Only an unambiguous true counts."""
    _mock_token_endpoint(_sign_id_token(email_verified=claim))
    client = _make_client()

    profile = await client.exchange_code(code="auth-code-123")

    assert profile.email_verified is expected
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_missing_email_verified_claim_is_treated_as_unverified():
    token_claims = {"email_verified": None}
    _mock_token_endpoint(_sign_id_token(**token_claims))
    client = _make_client()

    profile = await client.exchange_code(code="auth-code-123")

    assert profile.email_verified is False
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_missing_email_claim_is_rejected_cleanly_not_a_key_error():
    _mock_token_endpoint(_sign_id_token(email=None))
    client = _make_client()

    with pytest.raises(UnauthorizedException):
        await client.exchange_code(code="auth-code-123")
    await client.close()


# ------------------------------------------------------------------
# redirect_uri handling (native Google Sign-In serverAuthCode)
# ------------------------------------------------------------------
def _sent_redirect_uri(route) -> list[str]:
    from urllib.parse import parse_qs

    form = parse_qs(route.calls.last.request.content.decode(), keep_blank_values=True)
    return form["redirect_uri"]


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({}, "http://localhost:8000/callback"),  # omitted -> configured GOOGLE_REDIRECT_URI
        ({"redirect_uri": None}, "http://localhost:8000/callback"),  # explicit None/JSON null -> fallback too
        ({"redirect_uri": ""}, ""),  # native SDK serverAuthCode: empty must reach Google as empty
        ({"redirect_uri": "https://app.example/cb"}, "https://app.example/cb"),  # web: exact value
    ],
    ids=["omitted", "none", "empty-string", "explicit"],
)
async def test_redirect_uri_sent_to_google(kwargs, expected):
    route = _mock_token_endpoint(_sign_id_token())
    client = _make_client()

    await client.exchange_code(code="auth-code-123", **kwargs)

    assert _sent_redirect_uri(route) == [expected]
    await client.close()

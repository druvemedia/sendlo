"""Tests for `AppleIdentityClient` and the Apple settings validation — no
live Apple app/credentials in this environment. Every Apple endpoint is
`respx`-mocked and every token is signed with a locally generated key (see
`apple_test_utils.py`), while the real verification code runs unmodified.
"""

import time
from urllib.parse import parse_qs

import httpx
import jwt as pyjwt
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.core.config import Settings
from app.services.apple_identity_client import (
    AppleIdentityClient,
    AppleProviderUnavailable,
    InvalidAppleCredential,
)
from tests.apple_test_utils import (
    CLIENT_ID,
    CLIENT_SECRET_KEY,
    JWKS_URL,
    KEY_ID,
    OTHER_RSA_KEY,
    REVOKE_URL,
    TEAM_ID,
    TOKEN_URL,
    apple_settings,
    jwks_body,
    mock_apple,
    new_nonce,
    sign_identity_token,
    unique_sub,
)

pytestmark = pytest.mark.asyncio


def _client(**settings_overrides) -> AppleIdentityClient:
    return AppleIdentityClient(apple_settings(**settings_overrides))


# ------------------------------------------------------------------
# Identity-token verification
# ------------------------------------------------------------------
@respx.mock
async def test_valid_identity_token_is_accepted():
    mock_apple(respx.mock)
    client = _client()
    sub, nonce = unique_sub(), new_nonce()

    identity = await client.verify_identity_token(
        sign_identity_token(sub=sub, raw_nonce=nonce, is_private_email="false"), raw_nonce=nonce
    )

    assert identity.sub == sub
    assert identity.audience == CLIENT_ID
    assert identity.email == "apple-user@example.com"
    assert identity.email_verified is True
    assert identity.is_private_email is False
    await client.close()


@respx.mock
async def test_signature_from_a_different_key_is_rejected():
    mock_apple(respx.mock)
    client = _client()
    nonce = new_nonce()
    forged = sign_identity_token(sub=unique_sub(), raw_nonce=nonce, key=OTHER_RSA_KEY)

    with pytest.raises(InvalidAppleCredential):
        await client.verify_identity_token(forged, raw_nonce=nonce)
    await client.close()


@respx.mock
@pytest.mark.parametrize("algorithm", ["HS256", "none"])
async def test_non_rs256_tokens_are_rejected_before_any_key_fetch(algorithm):
    routes = mock_apple(respx.mock)
    client = _client()
    nonce = new_nonce()
    key = "x" * 32 if algorithm == "HS256" else None
    token = pyjwt.encode(
        {"iss": "https://appleid.apple.com", "aud": CLIENT_ID, "sub": "s", "iat": int(time.time()),
         "exp": int(time.time()) + 600, "nonce": "n"},
        key,
        algorithm=algorithm,
        headers={"kid": "test-apple-kid"},
    )

    with pytest.raises(InvalidAppleCredential):
        await client.verify_identity_token(token, raw_nonce=nonce)
    assert routes["jwks"].call_count == 0
    await client.close()


@respx.mock
async def test_unknown_kid_is_rejected_and_refetch_is_rate_limited():
    routes = mock_apple(respx.mock)
    client = _client()
    nonce = new_nonce()
    # Prime the cache with a valid token.
    await client.verify_identity_token(sign_identity_token(sub=unique_sub(), raw_nonce=nonce), raw_nonce=nonce)
    assert routes["jwks"].call_count == 1

    for i in range(5):
        with pytest.raises(InvalidAppleCredential):
            await client.verify_identity_token(
                sign_identity_token(sub=unique_sub(), raw_nonce=nonce, kid=f"forged-{i}"), raw_nonce=nonce
            )
    # Five unknown kids within the cooldown window: zero extra fetches.
    assert routes["jwks"].call_count == 1
    await client.close()


@respx.mock
async def test_unknown_kid_triggers_one_refetch_after_cooldown_for_key_rotation():
    respx.get(JWKS_URL).mock(
        side_effect=[
            httpx.Response(200, json=jwks_body()),
            httpx.Response(200, json=jwks_body(kid="rotated-kid", key=OTHER_RSA_KEY)),
        ]
    )
    # The client's clock starts 61s in the past (PyJWT checks iat/exp
    # against the real clock, so tokens must stay real-time) and then
    # catches up: past the refetch cooldown, still inside the cache lifetime.
    now = [time.time() - 61]
    client = AppleIdentityClient(apple_settings(), clock=lambda: now[0])
    nonce = new_nonce()
    first = sign_identity_token(sub=unique_sub(), raw_nonce=nonce, iat=int(now[0]), exp=int(now[0]) + 600)
    await client.verify_identity_token(first, raw_nonce=nonce)

    now[0] = time.time()
    rotated = sign_identity_token(sub=unique_sub(), raw_nonce=nonce, kid="rotated-kid", key=OTHER_RSA_KEY)
    identity = await client.verify_identity_token(rotated, raw_nonce=nonce)
    assert identity.sub
    await client.close()


@respx.mock
@pytest.mark.parametrize(
    "overrides",
    [
        {"iss": "https://accounts.google.com"},
        {"iss": "https://appleid.apple.com/"},
        {"aud": "com.someone.else"},
        {"aud": [CLIENT_ID, "com.someone.else"]},
        {"exp": int(time.time()) - 3600, "iat": int(time.time()) - 4200},
        {"iat": int(time.time()) + 3600, "exp": int(time.time()) + 4200},
        {"iat": int(time.time()) - 3600, "exp": int(time.time()) + 600},
        {"sub": ""},
    ],
    ids=["wrong-issuer", "issuer-trailing-slash", "wrong-audience", "multi-audience", "expired",
         "iat-in-future", "iat-too-old", "empty-subject"],
)
async def test_claim_violations_are_rejected(overrides):
    mock_apple(respx.mock)
    client = _client()
    nonce = new_nonce()
    overrides = dict(overrides)
    sub = overrides.pop("sub", unique_sub())

    with pytest.raises(InvalidAppleCredential) as exc_info:
        await client.verify_identity_token(
            sign_identity_token(sub=sub, raw_nonce=nonce, **overrides), raw_nonce=nonce
        )
    # One fixed message; no library/provider detail reaches the client.
    assert exc_info.value.message == "Invalid Apple credential"
    await client.close()


@respx.mock
async def test_nonce_mismatch_is_rejected():
    mock_apple(respx.mock)
    client = _client()

    with pytest.raises(InvalidAppleCredential):
        await client.verify_identity_token(
            sign_identity_token(sub=unique_sub(), raw_nonce=new_nonce()), raw_nonce=new_nonce()
        )
    await client.close()


@respx.mock
async def test_missing_nonce_claim_is_rejected():
    mock_apple(respx.mock)
    client = _client()

    with pytest.raises(InvalidAppleCredential):
        await client.verify_identity_token(sign_identity_token(sub=unique_sub(), raw_nonce=None), raw_nonce=new_nonce())
    await client.close()


@respx.mock
async def test_raw_nonce_itself_in_the_claim_is_rejected():
    """The claim must be the SHA-256 of the raw nonce, not the raw nonce."""
    mock_apple(respx.mock)
    client = _client()
    nonce = new_nonce()

    with pytest.raises(InvalidAppleCredential):
        await client.verify_identity_token(
            sign_identity_token(sub=unique_sub(), raw_nonce=None, nonce=nonce), raw_nonce=nonce
        )
    await client.close()


@respx.mock
@pytest.mark.parametrize(
    ("email_verified", "is_private", "expected_verified", "expected_private"),
    [
        (True, True, True, True),
        ("true", "true", True, True),
        ("false", "false", False, False),
        (False, False, False, False),
        (None, None, False, False),
    ],
)
async def test_boolean_claims_accept_bool_or_string(email_verified, is_private, expected_verified, expected_private):
    mock_apple(respx.mock)
    client = _client()
    nonce = new_nonce()

    identity = await client.verify_identity_token(
        sign_identity_token(
            sub=unique_sub(), raw_nonce=nonce, email="x@privaterelay.appleid.com",
            email_verified=email_verified, is_private_email=is_private,
        ),
        raw_nonce=nonce,
    )

    assert identity.email_verified is expected_verified
    assert identity.is_private_email is expected_private
    await client.close()


@respx.mock
async def test_missing_email_is_returned_as_none_not_an_error():
    """Returning sign-ins may omit the email — verification must not fail."""
    mock_apple(respx.mock)
    client = _client()
    nonce = new_nonce()

    identity = await client.verify_identity_token(
        sign_identity_token(sub=unique_sub(), raw_nonce=nonce, email=None), raw_nonce=nonce
    )

    assert identity.email is None
    assert identity.email_verified is False
    await client.close()


@respx.mock
async def test_jwks_network_failure_with_no_cached_keys_is_provider_unavailable():
    respx.get(JWKS_URL).mock(side_effect=httpx.ConnectError("boom"))
    client = _client()
    nonce = new_nonce()

    with pytest.raises(AppleProviderUnavailable):
        await client.verify_identity_token(sign_identity_token(sub=unique_sub(), raw_nonce=nonce), raw_nonce=nonce)
    await client.close()


@respx.mock
async def test_jwks_failure_after_cache_expiry_keeps_serving_last_known_keys():
    respx.get(JWKS_URL).mock(side_effect=[httpx.Response(200, json=jwks_body()), httpx.Response(503)])
    now = [time.time() - 3700]
    client = AppleIdentityClient(apple_settings(), clock=lambda: now[0])
    nonce = new_nonce()
    first = sign_identity_token(sub=unique_sub(), raw_nonce=nonce, iat=int(now[0]), exp=int(time.time()) + 600)
    await client.verify_identity_token(first, raw_nonce=nonce)
    # (iat is 3700s "old" by the real clock but brand-new by the client's.)

    now[0] = time.time()  # cache expired; refetch fails
    token = sign_identity_token(sub=unique_sub(), raw_nonce=nonce)
    identity = await client.verify_identity_token(token, raw_nonce=nonce)
    assert identity.sub
    await client.close()


# ------------------------------------------------------------------
# Authorization-code exchange / revocation / client secret
# ------------------------------------------------------------------
def _decode_client_secret(request: httpx.Request) -> dict:
    form = parse_qs(request.content.decode("utf-8"))
    secret = form["client_secret"][0]
    header = pyjwt.get_unverified_header(secret)
    assert header["alg"] == "ES256"
    assert header["kid"] == KEY_ID
    return pyjwt.decode(
        secret, CLIENT_SECRET_KEY.public_key(), algorithms=["ES256"], audience="https://appleid.apple.com"
    )


@respx.mock
async def test_exchange_returns_refresh_token_with_a_correct_client_secret():
    sub = unique_sub()
    routes = mock_apple(respx.mock, sub=sub, refresh_token="rt-123")
    client = _client()

    grant = await client.exchange_authorization_code("auth-code", client_id=CLIENT_ID)

    assert grant.sub == sub
    assert grant.refresh_token == "rt-123"
    request = routes["token"].calls.last.request
    form = parse_qs(request.content.decode("utf-8"))
    assert form["grant_type"] == ["authorization_code"]
    assert form["client_id"] == [CLIENT_ID]
    claims = _decode_client_secret(request)
    assert claims["iss"] == TEAM_ID
    assert claims["sub"] == CLIENT_ID
    assert 0 < claims["exp"] - claims["iat"] <= 300
    await client.close()


@respx.mock
async def test_exchange_invalid_grant_is_an_invalid_credential():
    mock_apple(respx.mock)
    respx.post(TOKEN_URL).mock(return_value=httpx.Response(400, json={"error": "invalid_grant"}))
    client = _client()

    with pytest.raises(InvalidAppleCredential):
        await client.exchange_authorization_code("used-code", client_id=CLIENT_ID)
    await client.close()


@respx.mock
@pytest.mark.parametrize(
    "response",
    [httpx.Response(500, text="<html>secret internals</html>"), httpx.Response(400, json={"error": "invalid_client"})],
)
async def test_exchange_provider_failure_is_unavailable_without_leaking_body(response):
    mock_apple(respx.mock)
    respx.post(TOKEN_URL).mock(return_value=response)
    client = _client()

    with pytest.raises(AppleProviderUnavailable) as exc_info:
        await client.exchange_authorization_code("auth-code", client_id=CLIENT_ID)
    assert "secret internals" not in exc_info.value.message
    assert "invalid_client" not in exc_info.value.message
    await client.close()


@respx.mock
async def test_exchange_transport_failure_is_unavailable():
    respx.post(TOKEN_URL).mock(side_effect=httpx.ReadTimeout("slow"))
    client = _client()

    with pytest.raises(AppleProviderUnavailable):
        await client.exchange_authorization_code("auth-code", client_id=CLIENT_ID)
    await client.close()


@respx.mock
async def test_exchange_rejects_unconfigured_client_id():
    client = _client()

    with pytest.raises(AppleProviderUnavailable):
        await client.exchange_authorization_code("auth-code", client_id="com.not.configured")
    await client.close()


@respx.mock
async def test_revoke_posts_refresh_token_hint():
    routes = mock_apple(respx.mock)
    client = _client()

    await client.revoke_refresh_token("rt-123", client_id=CLIENT_ID)

    form = parse_qs(routes["revoke"].calls.last.request.content.decode("utf-8"))
    assert form["token"] == ["rt-123"]
    assert form["token_type_hint"] == ["refresh_token"]
    _decode_client_secret(routes["revoke"].calls.last.request)
    await client.close()


@respx.mock
@pytest.mark.parametrize("side_effect", [httpx.Response(400, json={"error": "invalid_client"}), httpx.ConnectError("x")])
async def test_revoke_failure_raises_never_reports_success(side_effect):
    respx.post(REVOKE_URL).mock(side_effect=[side_effect])
    client = _client()

    with pytest.raises(AppleProviderUnavailable):
        await client.revoke_refresh_token("rt-123", client_id=CLIENT_ID)
    await client.close()


# ------------------------------------------------------------------
# Settings validation (APPLE_SIGN_IN_ENABLED)
# ------------------------------------------------------------------
def test_disabled_by_default_and_needs_no_apple_config():
    settings = Settings()
    assert settings.apple_sign_in_enabled is False
    assert AppleIdentityClient(settings).is_enabled is False


@pytest.mark.parametrize(
    "overrides",
    [
        {"APPLE_TEAM_ID": ""},
        {"APPLE_KEY_ID": "short"},
        {"APPLE_CLIENT_IDS": " , "},
        {"APPLE_PRIVATE_KEY": "not a pem"},
        {
            "APPLE_PRIVATE_KEY": rsa.generate_private_key(public_exponent=65537, key_size=2048)
            .private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
            .decode()
        },
        {"ENVIRONMENT": "production"},  # still on the public dev TOKEN_ENCRYPTION_KEY
    ],
    ids=["team-id", "key-id", "client-ids", "bad-pem", "rsa-key", "prod-dev-encryption-key"],
)
def test_enabled_with_invalid_config_fails_fast_without_echoing_values(overrides):
    with pytest.raises(ValueError) as exc_info:
        apple_settings(**overrides)
    assert "BEGIN" not in str(exc_info.value)
    assert "not a pem" not in str(exc_info.value)


def test_enabled_with_complete_config_parses_client_id_list():
    settings = apple_settings(APPLE_CLIENT_IDS=f"{CLIENT_ID}, com.druvemedia.web ")
    assert settings.apple_client_id_list == [CLIENT_ID, "com.druvemedia.web"]
    assert "BEGIN PRIVATE KEY" in settings.apple_private_key_pem

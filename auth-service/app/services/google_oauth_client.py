"""Google Sign-In via the authorization code flow: the backend holds
`google_client_secret` and exchanges the code server-side (rather than
trusting a client-supplied id_token directly), keeping the door open for
Google API access later without a redesign.

Verifies the returned id_token's signature (via Google's JWKS), audience,
issuer, and expiration — not just the signature. `email_verified` is passed
through from Google's own claim rather than assumed true just because
Google is the provider (some Workspace/G Suite accounts can have an
unverified email); `AuthService`/`UserRepository.create_verified_user`
decide what that means for account state.

Untested against real Google servers in this environment (no live OAuth
client reachable from here); `tests/test_google_oauth_client.py` signs a
fake id_token with a locally generated RSA keypair and mocks both the token
endpoint and the JWKS endpoint, exercising the full verification path
(including rejecting wrong-audience/wrong-issuer tokens) without needing
real Google credentials.
"""

import asyncio

import httpx
import jwt
from jwt import PyJWKClient

from app.core.config import Settings
from app.utils.claims import claim_is_true
from sendlo_shared.exceptions import ExternalServiceException, UnauthorizedException
from sendlo_shared.logging import get_logger

logger = get_logger("auth-service.google_oauth_client")

_MAX_DIAGNOSTIC_LENGTH = 200


def _safe_google_error_detail(response: httpx.Response) -> str:
    """Google's documented OAuth error shape is `{"error": ..., "error_
    description": ...}` — extracting just those two fields (and truncating)
    keeps the exception message diagnostic without embedding the full raw
    response body, which the shared exception handler would otherwise log
    verbatim via `AppException.message`.
    """
    try:
        body = response.json()
    except ValueError:
        return "non-JSON response"
    if not isinstance(body, dict):
        return "unexpected response shape"
    error = body.get("error", "unknown_error")
    description = body.get("error_description", "")
    detail = f"{error}: {description}" if description else str(error)
    return detail[:_MAX_DIAGNOSTIC_LENGTH]


_GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
_GOOGLE_JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
# Google documents both forms as valid `iss` values for id_tokens.
_VALID_ISSUERS = {"https://accounts.google.com", "accounts.google.com"}


class GoogleProfile:
    def __init__(
        self, *, sub: str, email: str, email_verified: bool, name: str, picture: str | None = None
    ) -> None:
        self.sub = sub
        self.email = email
        self.email_verified = email_verified
        self.name = name
        # Google's own CDN URL — never persisted or exposed as-is; see
        # `AvatarService`, which downloads/validates/re-hosts it before it
        # ever becomes `User.avatar_url`.
        self.picture = picture


class GoogleOAuthClient:
    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
        jwks_client: PyJWKClient | None = None,
    ) -> None:
        self._settings = settings
        self._http = http_client or httpx.AsyncClient(timeout=15.0)
        # PyJWKClient fetches/caches Google's public keys via a blocking
        # HTTP call — run it off the event loop (see exchange_code) rather
        # than blocking every other in-flight request during a cache miss.
        self._jwks_client = jwks_client or PyJWKClient(_GOOGLE_JWKS_URL)

    async def close(self) -> None:
        await self._http.aclose()

    async def exchange_code(
        self, *, code: str, redirect_uri: str | None = None, code_verifier: str | None = None
    ) -> GoogleProfile:
        data = {
            "code": code,
            "client_id": self._settings.google_client_id,
            "client_secret": self._settings.google_client_secret,
            # `None` (field omitted / JSON null) falls back to the configured
            # web redirect URI. An explicit "" is forwarded as-is: the native
            # Google Sign-In SDK's `serverAuthCode` was issued without a
            # redirect URI and must be redeemed with an empty one — the old
            # `redirect_uri or ...` silently replaced it with the web URI.
            "redirect_uri": redirect_uri if redirect_uri is not None else self._settings.google_redirect_uri,
            "grant_type": "authorization_code",
        }
        # PKCE (mobile only) — the web flow never sends this, and Google
        # only expects it when the original /authorize request carried a
        # matching code_challenge, so omitting the key entirely for web
        # keeps that request byte-for-byte what it was before PKCE support
        # existed.
        if code_verifier:
            data["code_verifier"] = code_verifier
        try:
            response = await self._http.post(_GOOGLE_TOKEN_URL, data=data)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            logger.warning("google_oauth.token_exchange_failed", extra={"status_code": exc.response.status_code})
            raise ExternalServiceException(
                f"Google token exchange failed (status={exc.response.status_code}): "
                f"{_safe_google_error_detail(exc.response)}"
            ) from exc
        except httpx.HTTPError as exc:
            logger.warning("google_oauth.transport_error", extra={"error": str(exc)})
            raise ExternalServiceException(f"Google token exchange failed: {exc}") from exc

        id_token = response.json().get("id_token")
        if not id_token:
            raise ExternalServiceException("Google token response did not include an id_token")

        return await asyncio.to_thread(self._verify_id_token, id_token)

    def _verify_id_token(self, id_token: str) -> GoogleProfile:
        try:
            signing_key = self._jwks_client.get_signing_key_from_jwt(id_token)
            payload = jwt.decode(
                id_token,
                signing_key.key,
                algorithms=["RS256"],
                audience=self._settings.google_client_id,
            )
        except jwt.PyJWTError as exc:
            raise UnauthorizedException(f"Invalid Google identity token: {exc}") from exc

        # PyJWT's `issuer` option only matches a single exact string; Google
        # documents two valid forms, so this is checked manually rather than
        # via jwt.decode(..., issuer=...).
        if payload.get("iss") not in _VALID_ISSUERS:
            raise UnauthorizedException("Invalid Google identity token issuer")

        # A token without an email (the `email` scope wasn't granted) used to
        # surface as a raw KeyError/500; every caller needs an email.
        email = payload.get("email")
        if not email:
            raise UnauthorizedException("Invalid Google identity token: missing email claim")

        return GoogleProfile(
            sub=payload["sub"],
            email=email,
            # Strict: only an unambiguous `true` counts as verified — a
            # missing claim or a string "false" must never read as verified
            # (`bool("false")` is True). See `app.utils.claims`.
            email_verified=claim_is_true(payload.get("email_verified")),
            name=payload.get("name", ""),
            # Present whenever the `profile` scope is granted — the same
            # scope already required for `name`, so no additional consent
            # is needed to read it. Absent for some accounts (no photo set).
            picture=payload.get("picture"),
        )

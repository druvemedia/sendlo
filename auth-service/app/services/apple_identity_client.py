"""Sign in with Apple — native iOS flow, verified server-side.

The iOS app obtains an `identityToken` + one-time `authorizationCode` from
AuthenticationServices and posts both here. This client:

1. Verifies the identity token: RS256 signature against Apple's published
   keys (selected by `kid`), exact issuer, exact audience allow-list
   (`APPLE_CLIENT_IDS`), `exp`, a sane and recent `iat`, a non-empty `sub`,
   and the nonce binding (`nonce` claim == SHA-256 hex of the raw nonce the
   client generated for this sign-in).
2. Exchanges the authorization code at Apple's token endpoint (client
   secret = a short-lived ES256 JWT signed with the Sign in with Apple key)
   for a refresh token, whose only use is revoking Apple access on unlink /
   account deletion (Apple's account-deletion guidance for apps offering
   Sign in with Apple).
3. Revokes that refresh token.

Mirrors `GoogleOAuthClient`'s shape (settings-injected, optional injectable
`httpx.AsyncClient`, closed in `main.py`'s lifespan). Uses only the
existing `pyjwt[crypto]`/`cryptography`/`httpx` dependencies.

Keys: fetched with async `httpx` (no blocking `PyJWKClient`/urllib call on
the event loop, unlike the Google client's JWKS fetch) and cached for an
hour. An unknown `kid` triggers at most one refetch per cooldown window, so
a stream of garbage tokens with random `kid`s cannot amplify into a stream
of outbound requests to Apple.

Never logged or put in an exception message: identity tokens, authorization
codes, refresh tokens, client secrets, the private key. The shared exception
handler logs `exc.message` verbatim, so every message raised from here is a
fixed string.

Untested against Apple's live servers in this environment (no Apple
Developer credentials here); `tests/test_apple_identity_client.py` signs
tokens with locally generated keys and `respx`-mocks every Apple endpoint.
"""

import asyncio
import hashlib
import hmac
import time
from dataclasses import dataclass

import httpx
import jwt
from jwt import PyJWK

from app.core.config import Settings
from app.utils.claims import claim_is_true
from sendlo_shared.exceptions import ExternalServiceException, UnauthorizedException
from sendlo_shared.logging import get_logger

logger = get_logger("auth-service.apple_identity_client")

APPLE_ISSUER = "https://appleid.apple.com"
_APPLE_JWKS_URL = "https://appleid.apple.com/auth/keys"
_APPLE_TOKEN_URL = "https://appleid.apple.com/auth/token"
_APPLE_REVOKE_URL = "https://appleid.apple.com/auth/revoke"

_ALLOWED_ALGORITHM = "RS256"
_CLOCK_SKEW_SECONDS = 60
_JWKS_CACHE_SECONDS = 3600
_JWKS_REFETCH_COOLDOWN_SECONDS = 60
_CLIENT_SECRET_LIFETIME_SECONDS = 300
_MAX_KID_LENGTH = 64
_MAX_SUBJECT_LENGTH = 255


class InvalidAppleCredential(UnauthorizedException):
    """Any reason an Apple credential can't be accepted — bad signature,
    wrong issuer/audience, expired, nonce mismatch, replay, rejected code.
    One fixed client-facing message for all of them; the specific reason is
    only logged server-side."""

    error_code = "INVALID_APPLE_CREDENTIAL"

    def __init__(self, message: str = "Invalid Apple credential", **kwargs) -> None:
        super().__init__(message, **kwargs)


class AppleProviderUnavailable(ExternalServiceException):
    error_code = "APPLE_PROVIDER_UNAVAILABLE"

    def __init__(
        self, message: str = "Sign in with Apple is temporarily unavailable. Please try again.", **kwargs
    ) -> None:
        super().__init__(message, **kwargs)


@dataclass(frozen=True)
class AppleIdentity:
    sub: str
    audience: str
    email: str | None
    email_verified: bool
    is_private_email: bool
    issued_at: int
    expires_at: int


@dataclass(frozen=True)
class AppleTokenGrant:
    sub: str
    refresh_token: str | None


def nonce_digest(raw_nonce: str) -> str:
    """The value the iOS client must set as the authorization request's
    `nonce` (lowercase hex SHA-256 of the raw nonce it sends us) — Apple
    copies it into the identity token's `nonce` claim."""
    return hashlib.sha256(raw_nonce.encode("utf-8")).hexdigest()


class AppleIdentityClient:
    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
        clock=time.time,
    ) -> None:
        self._settings = settings
        self._http = http_client or httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0))
        self._clock = clock
        self._keys: dict[str, PyJWK] = {}
        self._keys_fetched_at: float | None = None
        self._last_fetch_attempt_at: float | None = None
        self._keys_lock = asyncio.Lock()

    @property
    def is_enabled(self) -> bool:
        """Settings validation (`Settings._validate_apple_sign_in`) has already
        guaranteed every required value is present whenever this is True."""
        return self._settings.apple_sign_in_enabled

    async def close(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------
    # Identity-token verification
    # ------------------------------------------------------------------
    async def verify_identity_token(self, identity_token: str, *, raw_nonce: str) -> AppleIdentity:
        identity = await self._verify(identity_token, raw_nonce=raw_nonce, enforce_max_age=True)
        return identity

    async def _verify(self, token: str, *, raw_nonce: str | None, enforce_max_age: bool) -> AppleIdentity:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            self._reject("malformed")

        # Checked before any key lookup, so an unsigned (`alg: none`) or
        # HMAC-confused token never causes a JWKS fetch.
        kid = header.get("kid")
        if header.get("alg") != _ALLOWED_ALGORITHM:
            self._reject("algorithm")
        if not isinstance(kid, str) or not kid or len(kid) > _MAX_KID_LENGTH:
            self._reject("kid")

        key = await self._get_signing_key(kid)

        try:
            payload = jwt.decode(
                token,
                key.key,
                algorithms=[_ALLOWED_ALGORITHM],
                audience=self._settings.apple_client_id_list,
                issuer=APPLE_ISSUER,
                leeway=_CLOCK_SKEW_SECONDS,
                options={"require": ["iss", "aud", "exp", "iat", "sub"]},
            )
        except jwt.ExpiredSignatureError:
            self._reject("expired")
        except jwt.InvalidAudienceError:
            self._reject("audience")
        except jwt.InvalidIssuerError:
            self._reject("issuer")
        except jwt.PyJWTError as exc:
            self._reject(type(exc).__name__)

        audience = payload.get("aud")
        # Apple issues a single-string `aud`. PyJWT would also accept a list
        # intersecting the allow-list; a multi-audience token is not
        # something Apple issues, so refuse it rather than pick one.
        if not isinstance(audience, str) or audience not in self._settings.apple_client_id_list:
            self._reject("audience")

        now = self._clock()
        issued_at = payload.get("iat")
        if not isinstance(issued_at, (int, float)) or issued_at > now + _CLOCK_SKEW_SECONDS:
            self._reject("iat_future")
        if enforce_max_age and now - issued_at > self._settings.apple_id_token_max_age_seconds:
            self._reject("iat_too_old")

        subject = payload.get("sub")
        if not isinstance(subject, str) or not subject or len(subject) > _MAX_SUBJECT_LENGTH:
            self._reject("subject")

        if raw_nonce is not None:
            claimed_nonce = payload.get("nonce")
            # Fail closed: a nonce was generated for this sign-in, so a token
            # without one (or with a different one) was not minted for it.
            if not isinstance(claimed_nonce, str) or not hmac.compare_digest(
                claimed_nonce, nonce_digest(raw_nonce)
            ):
                self._reject("nonce")

        email = payload.get("email")
        if not isinstance(email, str) or not email.strip():
            email = None

        return AppleIdentity(
            sub=subject,
            audience=audience,
            email=email,
            email_verified=email is not None and claim_is_true(payload.get("email_verified")),
            is_private_email=claim_is_true(payload.get("is_private_email")),
            issued_at=int(issued_at),
            expires_at=int(payload["exp"]),
        )

    @staticmethod
    def _reject(reason: str):
        logger.info("apple.identity_token_rejected", extra={"reason": reason})
        raise InvalidAppleCredential()

    async def _get_signing_key(self, kid: str) -> PyJWK:
        now = self._clock()
        fresh = self._keys_fetched_at is not None and now - self._keys_fetched_at < _JWKS_CACHE_SECONDS
        if fresh and kid in self._keys:
            return self._keys[kid]

        async with self._keys_lock:
            now = self._clock()
            fresh = self._keys_fetched_at is not None and now - self._keys_fetched_at < _JWKS_CACHE_SECONDS
            if fresh and kid in self._keys:
                return self._keys[kid]
            cooling_down = (
                self._last_fetch_attempt_at is not None
                and now - self._last_fetch_attempt_at < _JWKS_REFETCH_COOLDOWN_SECONDS
            )
            # A stale cache always refetches; a fresh cache missing this kid
            # (Apple rotated keys, or a forged kid) refetches at most once
            # per cooldown window.
            if not fresh or not cooling_down:
                await self._refresh_keys()

        key = self._keys.get(kid)
        if key is None:
            self._reject("unknown_kid")
        return key

    async def _refresh_keys(self) -> None:
        self._last_fetch_attempt_at = self._clock()
        try:
            response = await self._http.get(_APPLE_JWKS_URL)
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("apple.jwks_fetch_failed", extra={"error_type": type(exc).__name__})
            if self._keys:
                return  # keep serving the last known keys rather than failing every sign-in
            raise AppleProviderUnavailable() from None

        keys: dict[str, PyJWK] = {}
        for jwk in body.get("keys", []) if isinstance(body, dict) else []:
            if not isinstance(jwk, dict) or jwk.get("kty") != "RSA":
                continue
            if jwk.get("alg") not in (None, _ALLOWED_ALGORITHM) or jwk.get("use") not in (None, "sig"):
                continue
            try:
                keys[jwk["kid"]] = PyJWK(jwk, algorithm=_ALLOWED_ALGORITHM)
            except (KeyError, jwt.PyJWTError):
                continue
        if not keys:
            logger.warning("apple.jwks_empty")
            if self._keys:
                return
            raise AppleProviderUnavailable()
        self._keys = keys
        self._keys_fetched_at = self._clock()

    # ------------------------------------------------------------------
    # Authorization-code exchange / revocation
    # ------------------------------------------------------------------
    def _client_secret(self, client_id: str) -> str:
        now = int(self._clock())
        return jwt.encode(
            {
                "iss": self._settings.apple_team_id,
                "iat": now,
                "exp": now + _CLIENT_SECRET_LIFETIME_SECONDS,
                "aud": APPLE_ISSUER,
                "sub": client_id,
            },
            self._settings.apple_private_key_pem,
            algorithm="ES256",
            headers={"kid": self._settings.apple_key_id},
        )

    def _require_known_client(self, client_id: str) -> None:
        if client_id not in self._settings.apple_client_id_list:
            # Only ever reached with an `aud` this client already verified, or
            # one stored from such a verification — a mismatch means config
            # changed underneath stored identities.
            logger.warning("apple.client_id_not_configured")
            raise AppleProviderUnavailable()

    async def exchange_authorization_code(self, code: str, *, client_id: str) -> AppleTokenGrant:
        self._require_known_client(client_id)
        data = {
            "client_id": client_id,
            "client_secret": self._client_secret(client_id),
            "code": code,
            "grant_type": "authorization_code",
        }
        try:
            response = await self._http.post(_APPLE_TOKEN_URL, data=data)
        except httpx.HTTPError as exc:
            logger.warning("apple.token_exchange_transport_error", extra={"error_type": type(exc).__name__})
            raise AppleProviderUnavailable() from None

        if response.status_code == 400 and _oauth_error(response) == "invalid_grant":
            # Expired, already-used, or not-for-this-client code: a credential
            # problem, not an Apple outage.
            logger.info("apple.token_exchange_invalid_grant")
            raise InvalidAppleCredential()
        if response.status_code != 200:
            logger.warning(
                "apple.token_exchange_failed",
                extra={"status_code": response.status_code, "oauth_error": _oauth_error(response)},
            )
            raise AppleProviderUnavailable()

        try:
            body = response.json()
        except ValueError:
            raise AppleProviderUnavailable() from None
        id_token = body.get("id_token") if isinstance(body, dict) else None
        if not isinstance(id_token, str):
            logger.warning("apple.token_exchange_missing_id_token")
            raise AppleProviderUnavailable()

        # The code-exchange id_token carries no client nonce, and its `iat`
        # is "now" by construction; signature/iss/aud/exp still apply.
        grant_identity = await self._verify(id_token, raw_nonce=None, enforce_max_age=False)
        refresh_token = body.get("refresh_token")
        return AppleTokenGrant(
            sub=grant_identity.sub,
            refresh_token=refresh_token if isinstance(refresh_token, str) and refresh_token else None,
        )

    async def revoke_refresh_token(self, refresh_token: str, *, client_id: str) -> None:
        """Raises `AppleProviderUnavailable` on any failure — callers decide
        whether that blocks their operation. Never reports success unless
        Apple returned 200."""
        self._require_known_client(client_id)
        data = {
            "client_id": client_id,
            "client_secret": self._client_secret(client_id),
            "token": refresh_token,
            "token_type_hint": "refresh_token",
        }
        try:
            response = await self._http.post(_APPLE_REVOKE_URL, data=data)
        except httpx.HTTPError as exc:
            logger.warning("apple.revoke_transport_error", extra={"error_type": type(exc).__name__})
            raise AppleProviderUnavailable() from None
        if response.status_code != 200:
            logger.warning(
                "apple.revoke_failed",
                extra={"status_code": response.status_code, "oauth_error": _oauth_error(response)},
            )
            raise AppleProviderUnavailable()


def _oauth_error(response: httpx.Response) -> str | None:
    """Apple's documented error body is `{"error": "<code>"}` — only that
    short code is ever surfaced (to logs), never the raw body."""
    try:
        body = response.json()
    except ValueError:
        return None
    error = body.get("error") if isinstance(body, dict) else None
    return error[:64] if isinstance(error, str) else None

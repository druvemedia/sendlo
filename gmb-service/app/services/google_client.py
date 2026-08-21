"""All Google Business Profile API knowledge lives in this one class.

If Google changes an endpoint, a field name, or an API version, this is the
only file that changes — nothing else in gmb-service (or, per the
architecture, any other Sendlo service) talks to Google directly.

Endpoint shapes follow Google's current, officially documented contracts
(verified against developers.google.com during the architecture discovery
phase — see docs/GMB_REVIEW_AUTOMATION_ARCHITECTURE.md, "Google API
Findings"), not older tutorials:
  - OAuth authorize/token/revoke: accounts.google.com / oauth2.googleapis.com
  - Identity resolution: the standard OpenID Connect userinfo endpoint
  - Account discovery: My Business Account Management API v1
    (`accounts.list`)
  - Location discovery: My Business Business Information API v1
    (`accounts.locations.list`)
Review listing/reply (legacy My Business API v4) is Phase 2+ and
deliberately not implemented here.

Untested against real Google servers in this environment (no live Google
Cloud OAuth client, no public HTTPS redirect URI to receive a real
callback) — same caveat instagram-service's `graph_client.py` documents for
Meta. Field names for `accounts.locations.list`'s `readMask` should be
double-checked against a live call on first real integration.
"""

import re
from urllib.parse import urlencode

import httpx

from app.core.config import Settings
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.google_client")

# Redacts bearer tokens out of logged headers/URLs — every authenticated
# call carries one, and it must never land in logs verbatim.
_REDACTED = "<redacted>"


def _redact_headers(headers: dict | None) -> dict | None:
    if headers is None:
        return None
    return {k: (_REDACTED if k.lower() == "authorization" else v) for k, v in headers.items()}


_TOKEN_PARAM_RE = re.compile(r"((?:access_token|refresh_token|client_secret)=)[^&]+")


def _redact_url(url: str) -> str:
    return _TOKEN_PARAM_RE.sub(rf"\1{_REDACTED}", url)


class GoogleBusinessProfileClient:
    """Thin wrapper over Google's OAuth + Business Profile APIs for
    connecting a Google identity and discovering its locations.
    """

    def __init__(self, settings: Settings, *, http_client: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._http = http_client or httpx.AsyncClient(timeout=15.0)

    async def close(self) -> None:
        await self._http.aclose()

    def _log_error(self, *, url: str, response: httpx.Response) -> None:
        try:
            body = response.json()
        except ValueError:
            body = {"raw_text": response.text}
        google_error = body.get("error", {}) if isinstance(body, dict) else {}
        logger.error(
            "google_api.error",
            extra={
                "google_error": {
                    "status": response.status_code,
                    "code": google_error.get("code") if isinstance(google_error, dict) else None,
                    "message": google_error.get("message") if isinstance(google_error, dict) else str(google_error),
                    "url": _redact_url(url),
                }
            },
        )

    async def _request(self, method: str, url: str, **kwargs) -> dict:
        kwargs["headers"] = {**kwargs.get("headers", {})}
        try:
            response = await self._http.request(method, url, **kwargs)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            self._log_error(url=url, response=exc.response)
            raise ExternalServiceException(
                f"Google API request to {url} failed: {exc.response.text}"
            ) from exc
        except httpx.HTTPError as exc:
            logger.error("google_api.transport_error", extra={"url": _redact_url(url), "error": str(exc)})
            raise ExternalServiceException(f"Google API request to {url} failed: {exc}") from exc
        if response.status_code == 204 or not response.content:
            return {}
        return response.json()

    def _auth_headers(self, access_token: str) -> dict:
        return {"Authorization": f"Bearer {access_token}"}

    # ------------------------------------------------------------------
    # OAuth
    # ------------------------------------------------------------------
    def build_authorization_url(self, *, state: str) -> str:
        """The URL the client redirects the user's browser to.

        `access_type=offline` + `prompt=consent` together guarantee Google
        returns a `refresh_token` on *every* completed consent, not just
        the very first one — without `prompt=consent`, a user who already
        granted this scope previously gets silently re-authorized with no
        refresh_token in the response, which would leave a stale/absent
        token unusable for any Phase 2+ background sync.
        """
        params = {
            "client_id": self._settings.gmb_client_id,
            "redirect_uri": self._settings.gmb_redirect_uri,
            "response_type": "code",
            "scope": self._settings.gmb_oauth_scopes,
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
            "state": state,
        }
        return f"{self._settings.gmb_oauth_authorize_base_url}?{urlencode(params)}"

    async def exchange_code_for_tokens(self, *, code: str) -> dict:
        """Authorization code -> access/refresh tokens.

        Returns Google's raw token response: `access_token`, `expires_in`,
        `scope`, `token_type`, and `refresh_token` (present only if this
        consent required showing the consent screen — see
        `build_authorization_url`'s docstring).
        """
        return await self._request(
            "POST",
            self._settings.gmb_oauth_token_url,
            data={
                "code": code,
                "client_id": self._settings.gmb_client_id,
                "client_secret": self._settings.gmb_client_secret,
                "redirect_uri": self._settings.gmb_redirect_uri,
                "grant_type": "authorization_code",
            },
        )

    async def refresh_access_token(self, *, refresh_token: str) -> dict:
        """`refresh_token` -> a new `access_token` (+ `expires_in`, `scope`).
        Google does not return a new `refresh_token` on this call.
        """
        return await self._request(
            "POST",
            self._settings.gmb_oauth_token_url,
            data={
                "refresh_token": refresh_token,
                "client_id": self._settings.gmb_client_id,
                "client_secret": self._settings.gmb_client_secret,
                "grant_type": "refresh_token",
            },
        )

    async def revoke_token(self, *, token: str) -> None:
        """Best-effort revocation on disconnect — failures are logged by
        `_request`/caller but must never block the local disconnect from
        completing (mirrors instagram-service's `unsubscribe_account_webhooks`
        being best-effort on the disconnect path).
        """
        await self._request(
            "POST",
            self._settings.gmb_oauth_revoke_url,
            data={"token": token},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )

    async def get_userinfo(self, *, access_token: str) -> dict:
        """The standard OpenID Connect userinfo response: `sub`, `email`,
        `email_verified`, `name`, `picture` (whichever the granted `openid
        email` scopes make available) — used once per connect to identify
        the Google account, the same way instagram-service calls `/me`
        right after its own token exchange.
        """
        return await self._request(
            "GET", self._settings.gmb_userinfo_url, headers=self._auth_headers(access_token)
        )

    # ------------------------------------------------------------------
    # Account / location discovery
    # ------------------------------------------------------------------
    async def list_business_accounts(self, *, access_token: str) -> list[dict]:
        """My Business Account Management API v1: every Business Profile
        "account" resource (e.g. "accounts/12345") this Google identity can
        access — distinct from, and a level above, individual locations.
        """
        url = f"{self._settings.gmb_account_management_base_url}/accounts"
        data = await self._request("GET", url, headers=self._auth_headers(access_token))
        return data.get("accounts", [])

    async def list_locations(self, *, access_token: str, account_resource: str) -> list[dict]:
        """My Business Business Information API v1: every location under
        `account_resource` (e.g. "accounts/12345"), paginated.

        `readMask` is required by this endpoint — requesting only the
        fields gmb-service actually persists (see `GmbLocation`). Full
        verification-state detection is out of scope for this call (Google
        exposes it more precisely via the Verifications API / the
        location's `metadata`); `location_service.py` treats
        `is_verified` as best-effort/unknown rather than asserting a value
        this client cannot confidently derive.
        """
        locations: list[dict] = []
        page_token: str | None = None
        base_url = f"{self._settings.gmb_business_information_base_url}/{account_resource}/locations"

        for _ in range(self._settings.location_discovery_max_pages):
            params = {"readMask": "name,title,storefrontAddress,metadata"}
            if page_token:
                params["pageToken"] = page_token
            data = await self._request(
                "GET", base_url, params=params, headers=self._auth_headers(access_token)
            )
            locations.extend(data.get("locations", []))
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        return locations

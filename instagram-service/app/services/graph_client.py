"""All Meta/Instagram Graph API knowledge lives in this one class.

If Meta changes an endpoint, a field name, or an API version, this is the
only file that changes — nothing else in instagram-service (or, per the
architecture, any other service) talks to Meta directly.

Untested against real Meta servers in this environment (no live Meta app,
no public HTTPS redirect URI to receive a real callback). Endpoint shapes
follow Meta's documented Graph API v21.0 contracts; `tests/test_graph_client.py`
verifies this client builds the right requests using mocked HTTP responses.
"""

from urllib.parse import urlencode

import httpx

from app.core.config import Settings
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import get_logger

logger = get_logger("instagram-service.graph_client")


class InstagramGraphClient:
    """Thin wrapper over Meta's Graph API for connecting and messaging Instagram accounts."""

    def __init__(self, settings: Settings, *, http_client: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._http = http_client or httpx.AsyncClient(
            base_url=settings.meta_graph_api_base_url, timeout=15.0
        )

    async def close(self) -> None:
        await self._http.aclose()

    async def _get(self, path: str, *, params: dict) -> dict:
        try:
            response = await self._http.get(path, params=params)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            logger.warning(
                "graph_api.http_error", extra={"path": path, "status_code": exc.response.status_code}
            )
            raise ExternalServiceException(
                f"Meta Graph API request to {path} failed: {exc.response.text}"
            ) from exc
        except httpx.HTTPError as exc:
            logger.warning("graph_api.transport_error", extra={"path": path, "error": str(exc)})
            raise ExternalServiceException(f"Meta Graph API request to {path} failed: {exc}") from exc
        return response.json()

    async def _post(self, path: str, *, params: dict) -> dict:
        try:
            response = await self._http.post(path, params=params)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise ExternalServiceException(
                f"Meta Graph API request to {path} failed: {exc.response.text}"
            ) from exc
        except httpx.HTTPError as exc:
            raise ExternalServiceException(f"Meta Graph API request to {path} failed: {exc}") from exc
        return response.json()

    async def _post_json(self, path: str, *, params: dict, json_body: dict) -> dict:
        """Like `_post`, but for endpoints (like Send API) that take a JSON
        body rather than encoding everything as query params.
        """
        try:
            response = await self._http.post(path, params=params, json=json_body)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            logger.warning(
                "graph_api.http_error", extra={"path": path, "status_code": exc.response.status_code}
            )
            raise ExternalServiceException(
                f"Meta Graph API request to {path} failed: {exc.response.text}"
            ) from exc
        except httpx.HTTPError as exc:
            logger.warning("graph_api.transport_error", extra={"path": path, "error": str(exc)})
            raise ExternalServiceException(f"Meta Graph API request to {path} failed: {exc}") from exc
        return response.json()

    async def _delete(self, path: str, *, params: dict) -> dict:
        try:
            response = await self._http.delete(path, params=params)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise ExternalServiceException(
                f"Meta Graph API request to {path} failed: {exc.response.text}"
            ) from exc
        except httpx.HTTPError as exc:
            raise ExternalServiceException(f"Meta Graph API request to {path} failed: {exc}") from exc
        return response.json()

    # ------------------------------------------------------------------
    # LEGACY: Facebook Login for Business (commented out, not deleted).
    #
    # This entire section implemented the pre-migration flow: authorize via
    # facebook.com -> exchange via graph.facebook.com -> enumerate the
    # user's Facebook Pages via /me/accounts -> find the Page with a linked
    # Instagram Business Account -> store and act using that PAGE's access
    # token. Instagram Login (below) replaces all of it: the Instagram
    # account authorizes directly, there is no Page, and the token Meta
    # returns is already scoped to the Instagram account itself.
    #
    # Kept for reference only, per explicit instruction not to delete it.
    # Do not call any of these — `_settings.meta_oauth_dialog_base_url` /
    # `meta_graph_api_base_url` no longer point at Facebook hosts, so these
    # would build broken requests if re-enabled as-is.
    # ------------------------------------------------------------------
    # def build_authorization_url(self, *, state: str) -> str:
    #     """The URL the client redirects the user's browser to."""
    #     params = {
    #         "client_id": self._settings.meta_app_id,
    #         "redirect_uri": self._settings.meta_redirect_uri,
    #         "state": state,
    #         "scope": self._settings.meta_oauth_scopes,
    #         "response_type": "code",
    #     }
    #     return f"{self._settings.meta_oauth_dialog_base_url}?{urlencode(params)}"
    #
    # async def exchange_code_for_short_lived_token(self, *, code: str) -> str:
    #     """Step 1 of the OAuth dance: authorization code -> short-lived user access token."""
    #     data = await self._get(
    #         "/oauth/access_token",
    #         params={
    #             "client_id": self._settings.meta_app_id,
    #             "client_secret": self._settings.meta_app_secret,
    #             "redirect_uri": self._settings.meta_redirect_uri,
    #             "code": code,
    #         },
    #     )
    #     return data["access_token"]
    #
    # async def exchange_for_long_lived_token(self, *, short_lived_token: str) -> tuple[str, int | None]:
    #     """Step 2: short-lived (~1hr) user token -> long-lived (~60 day) user token."""
    #     data = await self._get(
    #         "/oauth/access_token",
    #         params={
    #             "grant_type": "fb_exchange_token",
    #             "client_id": self._settings.meta_app_id,
    #             "client_secret": self._settings.meta_app_secret,
    #             "fb_exchange_token": short_lived_token,
    #         },
    #     )
    #     return data["access_token"], data.get("expires_in")
    #
    # async def get_facebook_pages(self, *, user_access_token: str) -> list[dict]:
    #     """The Facebook Pages this user manages, each with its own page access token."""
    #     data = await self._get("/me/accounts", params={"access_token": user_access_token})
    #     return data.get("data", [])
    #
    # async def get_instagram_business_account_id(
    #     self, *, page_id: str, page_access_token: str
    # ) -> str | None:
    #     """The Instagram professional account connected to this Facebook Page, if any."""
    #     data = await self._get(
    #         f"/{page_id}",
    #         params={"fields": "instagram_business_account", "access_token": page_access_token},
    #     )
    #     account = data.get("instagram_business_account")
    #     return account["id"] if account else None
    #
    # async def get_instagram_account_details_legacy(
    #     self, *, instagram_user_id: str, page_access_token: str
    # ) -> dict:
    #     """Username and account type for the connected IG business account,
    #     fetched using the PAGE's access token (not the IG account's own)."""
    #     return await self._get(
    #         f"/{instagram_user_id}",
    #         params={"fields": "username,account_type", "access_token": page_access_token},
    #     )
    #
    # async def subscribe_page_webhooks(self, *, page_id: str, page_access_token: str) -> bool:
    #     """Subscribe this Page to the webhook fields we care about (e.g. `comments`)."""
    #     data = await self._post(
    #         f"/{page_id}/subscribed_apps",
    #         params={
    #             "subscribed_fields": self._settings.meta_webhook_fields,
    #             "access_token": page_access_token,
    #         },
    #     )
    #     return bool(data.get("success"))
    #
    # async def unsubscribe_page_webhooks(self, *, page_id: str, page_access_token: str) -> bool:
    #     """Called on disconnect so a revoked/removed account stops generating events."""
    #     data = await self._delete(
    #         f"/{page_id}/subscribed_apps", params={"access_token": page_access_token}
    #     )
    #     return bool(data.get("success"))
    #
    # async def send_dm_legacy(
    #     self, *, instagram_user_id: str, recipient_id: str, message: str, page_access_token: str
    # ) -> str | None:
    #     """Send a DM using the Page's access token, addressed at the IG user id."""
    #     data = await self._post_json(
    #         f"/{instagram_user_id}/messages",
    #         params={"access_token": page_access_token},
    #         json_body={"recipient": {"id": recipient_id}, "message": {"text": message}},
    #     )
    #     return data.get("message_id")

    # ------------------------------------------------------------------
    # OAuth — Instagram Login (Business Login for Instagram). The only
    # active flow. See Meta docs: developers.facebook.com/docs/instagram-
    # platform/instagram-api-with-instagram-login/business-login
    # ------------------------------------------------------------------
    def build_authorization_url(self, *, state: str) -> str:
        """The URL the client redirects the user's browser to. Hosted on
        instagram.com itself — there is no Facebook Page consent screen
        involved anywhere in this flow.
        """
        params = {
            "client_id": self._settings.meta_app_id,
            "redirect_uri": self._settings.meta_redirect_uri,
            "response_type": "code",
            "scope": self._settings.meta_oauth_scopes,
            "state": state,
        }
        return f"{self._settings.meta_oauth_dialog_base_url}?{urlencode(params)}"

    async def exchange_code_for_short_lived_token(self, *, code: str) -> tuple[str, str]:
        """Step 1: authorization code -> short-lived (~1hr) token.

        Unlike the legacy flow, this is a POST with a form-encoded body to
        `api.instagram.com` — a different host and HTTP method from every
        other call this client makes, used exactly once per connect.
        Instagram Login's response also returns the account's own
        Instagram-scoped `user_id` directly, so there is no Page-discovery
        step needed to find out which account just authorized — it IS the
        account. Returns (access_token, instagram_user_id).
        """
        try:
            response = await self._http.post(
                f"{self._settings.meta_token_exchange_base_url}/oauth/access_token",
                data={
                    "client_id": self._settings.meta_app_id,
                    "client_secret": self._settings.meta_app_secret,
                    "grant_type": "authorization_code",
                    "redirect_uri": self._settings.meta_redirect_uri,
                    "code": code,
                },
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            logger.warning(
                "graph_api.http_error",
                extra={"path": "/oauth/access_token", "status_code": exc.response.status_code},
            )
            raise ExternalServiceException(
                f"Instagram token exchange failed: {exc.response.text}"
            ) from exc
        except httpx.HTTPError as exc:
            logger.warning("graph_api.transport_error", extra={"path": "/oauth/access_token", "error": str(exc)})
            raise ExternalServiceException(f"Instagram token exchange failed: {exc}") from exc

        data = response.json()
        return data["access_token"], str(data["user_id"])

    async def exchange_for_long_lived_token(self, *, short_lived_token: str) -> tuple[str, int | None]:
        """Step 2: short-lived token -> long-lived (~60 day) token.

        Documented as `GET graph.instagram.com/access_token` — unversioned,
        unlike every other graph.instagram.com call this client makes.
        Returns (access_token, expires_in_seconds).
        """
        data = await self._get(
            f"{self._settings.meta_graph_api_host}/access_token",
            params={
                "grant_type": "ig_exchange_token",
                "client_secret": self._settings.meta_app_secret,
                "access_token": short_lived_token,
            },
        )
        return data["access_token"], data.get("expires_in")

    async def refresh_long_lived_token(self, *, current_token: str) -> tuple[str, int | None]:
        """Refresh an existing long-lived token before its 60-day expiry.

        Documented as `GET graph.instagram.com/refresh_access_token` —
        Meta requires the token be at least 24h old; calling this too soon
        returns an error, which surfaces as `ExternalServiceException` like
        any other failed Graph call. This is genuinely load-bearing now
        (see `app/workers/token_refresh_worker.py`) — under the legacy flow
        this method existed but was never called, since Page tokens don't
        expire in practice.
        """
        data = await self._get(
            f"{self._settings.meta_graph_api_host}/refresh_access_token",
            params={"grant_type": "ig_refresh_token", "access_token": current_token},
        )
        return data["access_token"], data.get("expires_in")

    # ------------------------------------------------------------------
    # Account details
    # ------------------------------------------------------------------
    async def get_instagram_account_details(self, *, access_token: str) -> dict:
        """Username, account type, and the account's own scoped id — using
        the account's own token directly (`/me`), never a Page's.
        """
        return await self._get(
            "/me",
            params={"fields": "user_id,username,account_type", "access_token": access_token},
        )

    # ------------------------------------------------------------------
    # Webhook subscription
    # ------------------------------------------------------------------
    async def subscribe_account_webhooks(self, *, access_token: str) -> bool:
        """Subscribe THIS Instagram account to the webhook fields we care
        about. `/me/subscribed_apps`, authenticated by the account's own
        token — no Page id anywhere in this call, unlike the legacy
        `/{page_id}/subscribed_apps` edge.
        """
        data = await self._post(
            "/me/subscribed_apps",
            params={
                "subscribed_fields": self._settings.meta_webhook_fields,
                "access_token": access_token,
            },
        )
        return bool(data.get("success"))

    async def unsubscribe_account_webhooks(self, *, access_token: str) -> bool:
        """Called on disconnect so a revoked/removed account stops generating events."""
        data = await self._delete("/me/subscribed_apps", params={"access_token": access_token})
        return bool(data.get("success"))

    # ------------------------------------------------------------------
    # Messaging
    # ------------------------------------------------------------------
    async def send_dm(self, *, recipient_id: str, message: str, access_token: str) -> str | None:
        """Send a DM via the Instagram messaging API, addressed at `/me`
        since the access token itself already scopes the request to this
        one Instagram account — no account id needs to be named in the path.

        Returns Meta's `message_id` for the sent message, or `None` if the
        response didn't include one (defensive — every successful response
        is documented to include it, but this shouldn't raise over a missing
        optional field on a 2xx response).
        """
        data = await self._post_json(
            "/me/messages",
            params={"access_token": access_token},
            json_body={"recipient": {"id": recipient_id}, "message": {"text": message}},
        )
        return data.get("message_id")

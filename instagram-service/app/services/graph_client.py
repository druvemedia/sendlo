"""All Meta/Instagram Graph API knowledge lives in this one class.

If Meta changes an endpoint, a field name, or an API version, this is the
only file that changes — nothing else in instagram-service (or, per the
architecture, any other service) talks to Meta directly.

Untested against real Meta servers in this environment (no live Meta app,
no public HTTPS redirect URI to receive a real callback). Endpoint shapes
follow Meta's documented Graph API v21.0 contracts; `tests/test_graph_client.py`
verifies this client builds the right requests using mocked HTTP responses.
"""

import time
from collections.abc import Callable
from datetime import timezone
from email.utils import parsedate_to_datetime
from enum import StrEnum
from functools import partial
from typing import Any
from urllib.parse import urlencode

import httpx

from app.core.config import Settings
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import get_logger
from sendlo_shared.logging.privacy import REDACTED, scrub
from sendlo_shared.utils import utcnow

logger = get_logger("instagram-service.graph_client")

# Meta takes the account's access token (and, for one call, the platform-wide
# app secret) as URL parameters, and may quote a token back in its own error
# text ("Malformed access token ..."). So neither a request URL, nor an httpx
# exception (which quotes the URL), nor anything Meta answers may be logged or
# raised before `scrub`. `sendlo_shared.logging.privacy` guards the log
# output as a whole; this keeps the credentials out of what is passed on:
# exceptions, `last_error` columns and published events.
_SECRET_PARAM_KEYS = frozenset({"access_token", "client_secret", "code"})

_MAX_DIAGNOSTIC_LENGTH = 200


def _redact_params(params: dict | None) -> dict | None:
    if params is None:
        return None
    return {
        key: REDACTED if key in _SECRET_PARAM_KEYS else _shape(value) if key == "message" else value
        for key, value in params.items()
    }


# A public reply is sent as the `message` parameter, a DM as JSON: `recipient`
# and `message`. Of these only the shape is logged.
_SHAPE_KEYS_KEPT = frozenset({"type", "template_type"})


def _shape(value: Any) -> Any:
    """`value` with the length in place of every text."""
    if isinstance(value, dict):
        return {key: item if key in _SHAPE_KEYS_KEPT else _shape(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_shape(item) for item in value]
    return f"<{len(value)} chars>" if isinstance(value, str) else value


def _texts(value: Any) -> list[str]:
    """Every text in `value` that `_shape` hides. Meta may quote it back."""
    if isinstance(value, dict):
        return [text for key, item in value.items() if key not in _SHAPE_KEYS_KEPT for text in _texts(item)]
    if isinstance(value, list):
        return [text for item in value for text in _texts(item)]
    return [value] if isinstance(value, str) else []


def _response_body(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return {"raw_text": response.text}


def _meta_error(body: Any) -> dict:
    error = body.get("error") if isinstance(body, dict) else None
    return error if isinstance(error, dict) else {}


# The documented fields of Meta's error object, and the only part of its
# answer that is logged. The rest of the body is free-form and may hold
# anything, including the request it is answering.
_LOGGED_ERROR_FIELDS = ("message", "type", "code", "error_subcode", "is_transient", "fbtrace_id")


def _loggable_error(body: Any) -> dict:
    meta_error = _meta_error(body)
    return {"error": {field: meta_error[field] for field in _LOGGED_ERROR_FIELDS if field in meta_error}}


def _safe_meta_error_detail(body: Any) -> str:
    """Meta's documented error shape is `{"error": {"code": ..., "message":
    ...}}` — extracting just those two fields (and truncating) keeps a
    raised exception's message diagnostic without embedding the full raw
    response body, which the shared exception handler would otherwise log
    verbatim via `AppException.message`. `body` is already scrubbed.
    """
    if not isinstance(body, dict):
        return "unexpected response shape"
    if "raw_text" in body:
        return "non-JSON response"
    error = _meta_error(body)
    code = error.get("code", "unknown_error")
    message = error.get("message", "")
    detail = f"{code}: {message}" if message else str(code)
    return detail[:_MAX_DIAGNOSTIC_LENGTH]


class MetaConsentRequiredError(ExternalServiceException):
    """Meta's own "User consent is required to access the user profile"
    error — the specific, expected outcome if this user hasn't (yet, per
    Meta's documented consent model) messaged the business or clicked an
    icebreaker/persistent-menu/button interaction. A bare comment does not
    establish consent. See `FollowVerificationService`'s module docstring
    (instagram-service) for the full citation and the still-open question
    of whether Sendlo's own Private-Reply-then-button-tap pattern satisfies
    this in practice.
    """


class MetaGraphRateLimitedError(ExternalServiceException):
    """Meta's own Graph API rate limit rejected the call — distinct from
    `app.services.exceptions.MetaRateLimited`, which is Sendlo's own
    pre-flight limiter (`MetaRateLimiter`) tripping *before* ever calling
    Meta. This is Meta's API itself rejecting the request after the fact.
    """


# Meta's documented Graph-API-wide rate-limit error codes (not IG-specific):
# developers.facebook.com/docs/graph-api/guides/error-handling. Used as a
# defensive fallback alongside the HTTP 429 status itself.
_RATE_LIMIT_ERROR_CODES = frozenset({4, 17, 32, 613})


def _classify_follow_status_error(response: httpx.Response, body: Any) -> ExternalServiceException:
    """Meta's exact error code/subcode for "user consent required" isn't
    confirmed by documentation alone (see `get_user_follow_status`'s
    docstring) — this pattern-matches defensively on the response body's
    error message/status rather than assuming one exact shape, and falls
    back to a generic `ExternalServiceException` (never a guess at meaning)
    for anything unrecognized. Callers must map that generic case to
    `FollowCheckStatus.UNKNOWN`/`TEMPORARY_ERROR`, never to NOT_FOLLOWING.
    """
    meta_error = _meta_error(body)
    message = str(meta_error.get("message", ""))
    code = meta_error.get("code")

    if "consent" in message.lower():
        return MetaConsentRequiredError(f"Meta requires user consent for this profile lookup: {message}")
    if response.status_code == 429 or code in _RATE_LIMIT_ERROR_CODES:
        return MetaGraphRateLimitedError(
            f"Meta Graph API rate limit: {message or _safe_meta_error_detail(body)}"
        )
    return ExternalServiceException(f"Meta Graph API request failed: {_safe_meta_error_detail(body)}")


class TokenRefreshFailure(StrEnum):
    """What a failed token refresh says about the creator's connection."""

    TEMPORARY = "temporary"  # Meta or the network is having a problem: try again later
    REAUTH_REQUIRED = "reauth_required"  # Meta confirmed that only the creator can fix this
    UNKNOWN = "unknown"  # anything else: proves nothing about the creator's token


class TokenRefreshError(ExternalServiceException):
    """`refresh_long_lived_token` failed. Only `REAUTH_REQUIRED` is a reason
    to disconnect the account."""

    def __init__(
        self,
        message: str,
        *,
        failure: TokenRefreshFailure,
        status: int | None = None,
        error_code: int | None = None,
        error_subcode: int | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.failure = failure
        self.status = status
        self.error_code = error_code
        self.error_subcode = error_subcode
        self.retry_after_seconds = retry_after_seconds


# Codes whose documented advice is "wait and retry" (1 and 2 downtime, 341
# application limit, 368 temporary block), plus the rate-limit codes above:
# developers.facebook.com/docs/graph-api/guides/error-handling
_TEMPORARY_ERROR_CODES = _RATE_LIMIT_ERROR_CODES | {1, 2, 341, 368}
# Same page: 102/190 "get a new access token", 10 and 200-299 "permission is
# either not granted or has been removed".
_REAUTH_ERROR_CODES = frozenset({10, 102, 190, *range(200, 300)})


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _retry_after_seconds(response: httpx.Response) -> float | None:
    """`Retry-After`, as a number of seconds or an HTTP date."""
    header = response.headers.get("Retry-After", "").strip()
    if header.isascii() and header.isdigit():
        return float(header)
    try:
        at = parsedate_to_datetime(header)
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return max((at - utcnow()).total_seconds(), 0.0)


def _classify_refresh_error(response: httpx.Response, body: Any) -> TokenRefreshError:
    """The HTTP status alone never condemns a token: a 400 or 401 counts as
    `REAUTH_REQUIRED` only if Meta's error code says so. An error about
    Sendlo's own app (e.g. 101, or `invalid_client`) is `UNKNOWN`:
    reconnecting would not help the creator.
    """
    status = response.status_code
    meta_error = _meta_error(body)
    code = _as_int(meta_error.get("code"))
    if (
        status in (408, 429)
        or status >= 500
        or meta_error.get("is_transient") is True
        or code in _TEMPORARY_ERROR_CODES
    ):
        failure = TokenRefreshFailure.TEMPORARY
    elif code in _REAUTH_ERROR_CODES:
        failure = TokenRefreshFailure.REAUTH_REQUIRED
    else:
        failure = TokenRefreshFailure.UNKNOWN
    return TokenRefreshError(
        f"Instagram token refresh failed (status={status}): {_safe_meta_error_detail(body)}",
        failure=failure,
        status=status,
        error_code=code,
        error_subcode=_as_int(meta_error.get("error_subcode")),
        retry_after_seconds=_retry_after_seconds(response),
    )


def _build_message_body(message: str, buttons: list[dict] | None) -> dict:
    """Plain `{"text": ...}`, or a Button Template attachment when `buttons`
    is given — confirmed live to work on both `send_dm` (Private Reply) and
    `send_message` (Send API), same shape either way. `buttons` items are
    passed through verbatim (each already shaped like Meta's own
    `{"type": "web_url"|"postback", "title": ..., "url"|"payload": ...}`) —
    validating/limiting them (max 3, allowed types) is `SendDMExecutor`'s
    job, not this thin API-shape wrapper's.
    """
    if not buttons:
        return {"text": message}
    return {
        "attachment": {
            "type": "template",
            "payload": {"template_type": "button", "text": message, "buttons": buttons},
        }
    }


class InstagramGraphClient:
    """Thin wrapper over Meta's Graph API for connecting and messaging Instagram accounts."""

    def __init__(self, settings: Settings, *, http_client: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._http = http_client or httpx.AsyncClient(
            base_url=settings.meta_graph_api_base_url, timeout=15.0
        )

    async def close(self) -> None:
        await self._http.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        failure: str,
        params: dict | None = None,
        json_body: dict | None = None,
        form: dict | None = None,
        classify: Callable[[httpx.Response, Any], ExternalServiceException] | None = None,
        unreachable: Callable[[str], ExternalServiceException] = ExternalServiceException,
    ) -> dict:
        """Every call to Meta goes through here, so that logging and error
        handling keep credentials out in one place.

        `failure` starts the message of the raised `ExternalServiceException`;
        `classify` builds a more specific exception from the response and its
        (scrubbed) body, `unreachable` one for when there was no answer.
        """
        sent = {**(params or {}), **(form or {})}
        secrets = tuple(str(sent[key]) for key in _SECRET_PARAM_KEYS if sent.get(key))
        # If Meta quotes the request: the recipient's id is replaced like a
        # credential, and a string with the message in it is dropped.
        recipient = (json_body or {}).get("recipient") or {}
        secrets += tuple(_texts(recipient))
        texts = tuple(_texts([sent.get("message"), (json_body or {}).get("message")]))
        started = time.perf_counter()
        response: httpx.Response | None = None
        transport_error: dict = {}
        try:
            response = await self._http.request(method, path, params=params, json=json_body, data=form)
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            transport_error = {"error_type": type(exc).__name__, "error": scrub(str(exc), secrets, texts)}
        outcome = {
            "method": method,
            "path": path,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        }

        # Raised here, not inside an `except`, and without
        # `raise_for_status()`: an httpx exception kept as `__context__` would
        # carry the URL, and so the token, into every traceback.
        if response is None:
            logger.error("graph_api.transport_error", extra={**outcome, **transport_error})
            raise unreachable(f"{failure}: {transport_error['error'] or transport_error['error_type']}")
        body = _response_body(response)
        # A 2xx without JSON (a proxy's page, a cut-off answer) is a failure
        # too. Parsing it here would raise an error that quotes the answer.
        if not response.is_success or (isinstance(body, dict) and "raw_text" in body):
            body = scrub(body, secrets, texts)
            self._log_graph_error(
                outcome=outcome, params=sent, json_body=json_body, status=response.status_code, body=body
            )
            if classify is not None:
                raise classify(response, body)
            raise ExternalServiceException(
                f"{failure} (status={response.status_code}): {_safe_meta_error_detail(body)}"
            )
        logger.info("graph_api.request", extra={**outcome, "status_code": response.status_code})
        return body

    def _log_graph_error(
        self, *, outcome: dict, params: dict, json_body: dict | None, status: int, body: Any
    ) -> None:
        """Structured logging for any failed Graph API call: HTTP status,
        Meta's own `error.code`/`error_subcode`/`message`/`fbtrace_id` (the
        fields Meta support actually asks for when you file a ticket), the
        request and the shape of its payload (no credentials, message text
        or recipient), and the documented
        fields of Meta's error (scrubbed by the caller), never its raw
        answer. Replaces the old status-code-only logging,
        which wasn't enough to diagnose a 403 without re-running the
        request by hand.
        """
        meta_error = _meta_error(body)

        # Nested under one `graph_error` key rather than spread across
        # top-level `extra` fields: stdlib `logging` unconditionally raises
        # `KeyError` if `extra` contains a key named `message` (reserved by
        # `LogRecord`) — Meta's own error field is called exactly that.
        # Nesting sidesteps this (and any other accidental collision) for
        # every field at once instead of one at a time.
        safe_params = _redact_params(params)
        logger.error(
            "graph_api.error",
            extra={
                "graph_error": {
                    "status": status,
                    "error_code": meta_error.get("code"),
                    "error_subcode": meta_error.get("error_subcode"),
                    "message": meta_error.get("message"),
                    "fbtrace_id": meta_error.get("fbtrace_id"),
                    "url": f"{outcome['path']}?{urlencode(safe_params, safe='<>')}",
                    "payload": {"params": safe_params, "json_body": _shape(json_body)},
                    "response": _loggable_error(body),
                    "method": outcome["method"],
                    "latency_ms": outcome["latency_ms"],
                }
            },
        )

    async def _get(self, path: str, *, params: dict) -> dict:
        return await self._request("GET", path, params=params, failure=f"Meta Graph API request to {path} failed")

    async def _post(self, path: str, *, params: dict) -> dict:
        return await self._request("POST", path, params=params, failure=f"Meta Graph API request to {path} failed")

    async def _post_json(self, path: str, *, params: dict, json_body: dict) -> dict:
        """Like `_post`, but for endpoints (like Send API) that take a JSON
        body rather than encoding everything as query params.
        """
        return await self._request(
            "POST", path, params=params, json_body=json_body, failure=f"Meta Graph API request to {path} failed"
        )

    async def _delete(self, path: str, *, params: dict) -> dict:
        return await self._request("DELETE", path, params=params, failure=f"Meta Graph API request to {path} failed")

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
        data = await self._request(
            "POST",
            f"{self._settings.meta_token_exchange_base_url}/oauth/access_token",
            form={
                "client_id": self._settings.meta_app_id,
                "client_secret": self._settings.meta_app_secret,
                "grant_type": "authorization_code",
                "redirect_uri": self._settings.meta_redirect_uri,
                "code": code,
            },
            failure="Instagram token exchange failed",
        )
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
        Meta requires the token be at least 24h old. Every failure raises
        `TokenRefreshError`, which says whether the creator has to reconnect.
        This is genuinely load-bearing now
        (see `app/workers/token_refresh_worker.py`) — under the legacy flow
        this method existed but was never called, since Page tokens don't
        expire in practice.
        """
        data = await self._request(
            "GET",
            f"{self._settings.meta_graph_api_host}/refresh_access_token",
            params={"grant_type": "ig_refresh_token", "access_token": current_token},
            failure="Instagram token refresh failed",
            classify=_classify_refresh_error,
            unreachable=partial(TokenRefreshError, failure=TokenRefreshFailure.TEMPORARY),
        )
        token = data.get("access_token") if isinstance(data, dict) else None
        expires_in = data.get("expires_in") if isinstance(data, dict) else None
        if not token or not isinstance(token, str) or not (expires_in is None or (_as_int(expires_in) or 0) > 0):
            raise TokenRefreshError(
                "Instagram token refresh failed: Meta's answer holds no usable token",
                failure=TokenRefreshFailure.UNKNOWN,
                status=200,
            )
        return token, _as_int(expires_in)

    # ------------------------------------------------------------------
    # Account details
    # ------------------------------------------------------------------
    # One field list, one Graph round trip, for every caller that needs
    # account details — OAuth connect (`oauth_service.handle_callback`),
    # the manual refresh endpoint, and `profile_refresh_worker`'s periodic
    # sweep. Verified against Meta's Instagram User field reference
    # (developers.facebook.com/docs/instagram-platform/instagram-graph-api/
    # reference/ig-user) as available under Instagram Login; `account_type`
    # confirmed separately via a live call against a real connected account.
    _ACCOUNT_DETAIL_FIELDS = (
        "user_id,username,account_type,name,profile_picture_url,"
        "followers_count,media_count,biography,website"
    )

    async def get_instagram_account_details(self, *, access_token: str) -> dict:
        """Username, account type, profile fields, and the account's own
        scoped id — using the account's own token directly (`/me`), never
        a Page's.
        """
        return await self._get(
            "/me",
            params={"fields": self._ACCOUNT_DETAIL_FIELDS, "access_token": access_token},
        )

    # ------------------------------------------------------------------
    # Follow verification (Follow to Get Link) — Instagram User Profile API
    # ------------------------------------------------------------------
    _FOLLOW_STATUS_FIELDS = "is_user_follow_business"

    async def get_user_follow_status(self, *, instagram_scoped_id: str, access_token: str) -> dict:
        """`GET /{IGSID}?fields=is_user_follow_business` — whether this
        Instagram user follows the connected account, per Meta's documented
        Instagram User Profile API (Instagram Login scopes
        `instagram_business_basic`+`instagram_business_manage_messages`,
        already part of `settings.meta_oauth_scopes`).

        Requires Meta's own "user consent" precondition to already be met
        for this specific `instagram_scoped_id`: they've messaged the
        business, or clicked an icebreaker/persistent-menu/button
        interaction — a bare comment does NOT establish it. See
        `app/services/follow_verification.py`'s module docstring for the
        full citation and the still-open question of whether Sendlo's own
        Private-Reply-then-button-tap pattern satisfies this in practice —
        that uncertainty is exactly why this method raises a *specific*,
        recognizable exception for the consent-required case rather than a
        generic one.

        Raises `MetaConsentRequiredError`/`MetaGraphRateLimitedError` for
        those two recognized shapes, or a generic `ExternalServiceException`
        for anything else — callers must never guess at what an
        unrecognized error means (see `FollowCheckStatus.UNKNOWN`).
        """
        return await self._request(
            "GET",
            f"/{instagram_scoped_id}",
            params={"fields": self._FOLLOW_STATUS_FIELDS, "access_token": access_token},
            failure=f"Meta Graph API request to /{instagram_scoped_id} failed",
            classify=_classify_follow_status_error,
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
    # Messaging — Private Reply
    # ------------------------------------------------------------------
    async def send_dm(
        self,
        *,
        instagram_user_id: str,
        comment_id: str,
        message: str,
        access_token: str,
        buttons: list[dict] | None = None,
    ) -> str | None:
        """Send a Private Reply to the comment that triggered this automation.

        This is deliberately NOT Instagram's generic messaging Send API
        (`recipient: {"id": <IGSID>}`) — that call only succeeds after the
        recipient has themselves first sent the business account a DM,
        opening a 24-hour customer-service window; a commenter who has
        never DM'd the account has no such window, so that call is
        rejected with a 403. Private Replies
        (`recipient: {"comment_id": ...}`) are Meta's documented mechanism
        for exactly this comment-to-DM case, valid for up to 7 days after
        the comment — see
        developers.facebook.com/docs/instagram-platform/private-replies.

        Addressed at `/{instagram_user_id}/messages` (not `/me/messages`)
        to match Meta's Private Reply examples exactly, which always show
        the account's own id in the path.

        `buttons`, if given, sends a Button Template instead of plain text —
        confirmed live (not just from docs, which claim this endpoint is
        text-only): a real Button Template sent via this exact endpoint
        rendered correctly, and a real button tap delivered a real
        `messaging_postbacks` webhook.

        Returns Meta's `message_id` for the sent message, or `None` if the
        response didn't include one (defensive — every successful response
        is documented to include it, but this shouldn't raise over a missing
        optional field on a 2xx response).
        """
        data = await self._post_json(
            f"/{instagram_user_id}/messages",
            params={"access_token": access_token},
            json_body={
                "recipient": {"comment_id": comment_id},
                "message": _build_message_body(message, buttons),
            },
        )
        return data.get("message_id")

    # ------------------------------------------------------------------
    # Messaging — Send API (an open conversation only)
    # ------------------------------------------------------------------
    async def send_message(
        self,
        *,
        instagram_user_id: str,
        recipient_id: str,
        message: str,
        access_token: str,
        buttons: list[dict] | None = None,
    ) -> str | None:
        """Send a regular message (`recipient: {"id": <IGSID>}`) within an
        already-open 24-hour customer-service window — see `send_dm`'s
        docstring for why that's a *different* call from Private Reply, not
        an interchangeable one. Confirmed live: Meta rejects a second
        Private Reply against the same comment_id once one has already been
        sent, so any SEND_DM after a real conversation has opened
        (`WorkflowExecution.conversation_open`) must go through this method
        instead — see `SendDMExecutor`.

        Same endpoint as `send_dm` (`/{instagram_user_id}/messages`), only
        the `recipient` shape differs. `buttons` works the same way as on
        `send_dm` — see that method's docstring.
        """
        data = await self._post_json(
            f"/{instagram_user_id}/messages",
            params={"access_token": access_token},
            json_body={
                "recipient": {"id": recipient_id},
                "message": _build_message_body(message, buttons),
            },
        )
        return data.get("message_id")

    # ------------------------------------------------------------------
    # Comment moderation — public reply
    # ------------------------------------------------------------------
    async def reply_to_comment(self, *, comment_id: str, message: str, access_token: str) -> str | None:
        """Post a *public* reply to a comment — visible under the post,
        unlike `send_dm`'s Private Reply (which lands in the commenter's
        DM inbox). `POST /{comment_id}/replies`, `message` as a regular
        (not JSON-body) param — see
        developers.facebook.com/docs/instagram-platform/instagram-api-with-instagram-login/comment-moderation.
        Requires the `instagram_business_manage_comments` scope, already
        part of `settings.meta_oauth_scopes`.

        Returns the *new reply's own* comment id (Meta's response is
        `{"id": "<new-comment-id>"}` — a different id than the comment
        being replied to), or `None` if absent from the response
        (defensive, matching `send_dm`'s same posture on a missing
        optional field).
        """
        data = await self._post(
            f"/{comment_id}/replies",
            params={"message": message, "access_token": access_token},
        )
        return data.get("id")

    async def hide_comment(self, *, comment_id: str, access_token: str) -> bool:
        """Hide a comment (visible only to its author and the media owner) —
        `POST /{comment_id}` with `hide=true`. Deliberately no `hide: bool`
        parameter on this method: it only ever hides, never un-hides — see
        developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-comment.
        Requires the same `instagram_business_manage_comments` scope as
        `reply_to_comment`.

        Note (documented Meta limitation, not a bug here): a comment left by
        the media owner on their own post always displays regardless of
        this call — nothing to defend against, since a creator's automation
        would never target their own comment.
        """
        data = await self._post(
            f"/{comment_id}", params={"hide": "true", "access_token": access_token}
        )
        return bool(data.get("success"))

    # ------------------------------------------------------------------
    # Media (Foundation Sprint, Feature 2)
    # ------------------------------------------------------------------
    # Confirmed live against a real connected account (not assumed from
    # docs alone — the public Instagram Media reference is ambiguous about
    # exactly this): `/me/media` works under Instagram Login with the
    # account's own token, `media_type` is only ever IMAGE/VIDEO/
    # CAROUSEL_ALBUM (Reels are NOT a distinct media_type — identified via
    # `media_product_type == "REELS"`), and pagination is genuinely
    # cursor-based (`paging.cursors.after`), not time-window-only as one
    # doc summary suggested.
    _MEDIA_FIELDS = (
        "id,caption,media_type,media_product_type,media_url,permalink,"
        "thumbnail_url,timestamp,like_count,comments_count"
    )

    async def get_media(
        self, *, access_token: str, after: str | None = None, limit: int = 25
    ) -> dict:
        """One page of the account's own media, newest first. Returns the
        raw Graph response (`{"data": [...], "paging": {"cursors": {...}}}`)
        so the caller can drive its own pagination/stop-early logic — see
        `MediaSyncService`.
        """
        params: dict = {
            "fields": self._MEDIA_FIELDS,
            "access_token": access_token,
            "limit": limit,
        }
        if after is not None:
            params["after"] = after
        return await self._get("/me/media", params=params)

    async def get_media_url_fields(self, *, media_id: str, access_token: str) -> dict:
        """Re-fetches just `media_url`/`thumbnail_url` for one already-known
        media item — used by `media_url_refresh_worker`, not the incremental
        sync above. Both are temporary, expiring Meta CDN URLs (confirmed
        against Meta's current IG Media reference), so this is the one call
        that actually gets a fresh value.

        One media ID per call: the Instagram-Login media API surface
        (`graph.instagram.com`) has no documented multi-ID batch-fetch
        endpoint — verified against Meta's current reference docs before
        choosing this over batching (`graph.facebook.com`'s older `?ids=`
        convention does not apply here). `media_url_refresh_worker` bounds
        cost via its own batch-size/poll-interval config instead.
        """
        return await self._get(
            f"/{media_id}",
            params={"fields": "media_url,thumbnail_url", "access_token": access_token},
        )

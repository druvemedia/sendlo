"""All WhatsApp Cloud API knowledge lives in this one class.

If Meta changes an endpoint, a field name, or an API version, this is the
only file that changes — nothing else in whatsapp-service (or, per the
architecture, any other Sendlo service) talks to the Cloud API directly.

The Cloud API is Meta's Graph API under the WhatsApp product — same host
family and error shape as instagram-service's `graph_client.py`, just a
different set of edges. `get_phone_number_details` (Phase 1A) validates a
manually-entered System User access token at connect time (mirrors
instagram-service resolving `/me` right after token exchange, and
gmb-service resolving `userinfo`). `send_text_message` (Phase 1C) sends a
free-form reply within an open conversation.

Untested against real Meta servers in this environment: no live WhatsApp
Business Account/System User token available here. Endpoint shape follows
Meta's documented WhatsApp Cloud API contract (`GET /{phone_number_id}`).
Tests use `respx`-mocked HTTP, never a live Meta server — see
`tests/test_whatsapp_client.py`.
"""

from dataclasses import dataclass
from urllib.parse import quote

import httpx

from app.core.config import Settings
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import get_logger
from sendlo_shared.logging.privacy import scrub

logger = get_logger("whatsapp-service.whatsapp_client")

# The bearer token is sent as an `Authorization` header (never a URL query
# param, unlike some older Graph API examples) and `_log_error` never logs
# headers at all — so, unlike instagram-service/gmb-service's clients, there
# is nothing here that needs URL/header redaction. Meta's answers do: see
# `_meta_error`.
_MAX_DIAGNOSTIC_LENGTH = 200


def _meta_error(response: httpx.Response, *, secrets: tuple[str, ...], texts: tuple[str, ...] = ()) -> dict | None:
    """The `error` object of Meta's answer without what the request was made
    with: Meta's free text can repeat the token, the customer's number and the
    message. Scrubbed here, before anything is cut short: a part of a secret
    would no longer be recognised. `None`: the answer isn't JSON."""
    try:
        body = response.json()
    except ValueError:
        return None
    error = body.get("error", {}) if isinstance(body, dict) else {}
    return scrub(error, secrets, texts) if isinstance(error, dict) else {}


def _safe_whatsapp_error_detail(error: dict | None) -> str:
    """Meta's documented error shape is `{"error": {"code": ...,
    "message": ...}}` (same shape as every other Graph API product) —
    extracting just those two fields (and truncating) keeps a raised
    exception's message diagnostic without embedding the full raw response
    body. The message ends up in logs, in `last_error` and in API answers, so
    `error` must come from `_meta_error`.
    """
    if error is None:
        return "non-JSON response"
    code = error.get("code", "unknown_error")
    message = error.get("message", "")
    detail = f"{code}: {message}" if message else str(code)
    return detail[:_MAX_DIAGNOSTIC_LENGTH]


# Meta says to handle errors by `code`, not by HTTP status:
# https://developers.facebook.com/documentation/business-messaging/whatsapp/support/error-codes
# These codes mean "too many requests, try later", whatever the status is.
RATE_LIMIT_ERROR_CODES = frozenset(
    {
        4,  # app reached its API call rate limit
        80007,  # WhatsApp Business Account reached its rate limit
        130429,  # Cloud API message throughput reached
        131056,  # too many messages to the same recipient in a short time
    }
)

# Codes that waiting does not fix. They win over an HTTP 429.
PERMANENT_ERROR_CODES = frozenset(
    {
        0,  # cannot authenticate the app user
        3,  # missing capability or permission
        10,  # permission not granted or removed
        190,  # access token expired
        368,  # account restricted for a policy violation
        130497,  # account may not message this country
        131031,  # account locked
        131048,  # sending restricted because of spam reports; needs a person
    }
)


def meta_error_code(response: httpx.Response) -> int | None:
    """Meta's numeric `error.code`, or `None` if the body has no usable one."""
    try:
        code = response.json()["error"]["code"]
    except (ValueError, KeyError, TypeError):
        return None
    if isinstance(code, bool) or not isinstance(code, (int, str)):
        return None
    try:
        return int(code)
    except ValueError:
        return None


def _is_credentials_rejection(response: httpx.Response) -> bool:
    return response.status_code in (401, 403) and meta_error_code(response) not in RATE_LIMIT_ERROR_CODES


class WhatsAppCredentialsInvalidError(ExternalServiceException):
    """401/403 (without a rate-limit code) — the access token is invalid, expired, or lacks access to
    this phone number, or `phone_number_id` doesn't exist/belong to this
    token's Business. Raised specifically (not as a generic
    `ExternalServiceException`) so the manual-connect flow can return a
    clear "check your credentials" error instead of a generic 502.
    """


class MetaRequestError(ExternalServiceException):
    """A failed subscription or token check (WA-3). Carries Meta's numeric code only: its text can quote the token."""

    def __init__(self, message: str, *, code: int | None = None, permanent: bool = False) -> None:
        super().__init__(message)
        self.code = code
        # Meta refused the request itself; repeating it unchanged gives the same answer.
        self.permanent = permanent


# What `debug_token` answers when the token belongs to another Meta app.
_FOREIGN_APP_TOKEN_CODE = 100


@dataclass(frozen=True)
class TokenInfo:
    """`GET /debug_token`, reduced to what Sendlo decides on."""

    app_id: str | None
    is_valid: bool
    scopes: frozenset[str]
    # Permission -> the business assets it is limited to. A permission that applies to all assets has no entry.
    limited_to: dict[str, frozenset[str]]
    error_code: int | None


class WhatsAppClient:
    """Thin wrapper over the WhatsApp Cloud API."""

    def __init__(self, settings: Settings, *, http_client: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        # None: subscription management is off.
        self.meta_app_id: str | None = settings.meta_app_id or None
        self._http = http_client or httpx.AsyncClient(
            base_url=settings.whatsapp_graph_api_base_url, timeout=15.0
        )

    async def close(self) -> None:
        await self._http.aclose()

    def _log_error(self, *, url: str, response: httpx.Response, error: dict | None) -> None:
        meta_error = error or {}
        logger.error(
            "whatsapp_api.error",
            extra={
                "whatsapp_error": {
                    "status": response.status_code,
                    "error_code": meta_error.get("code"),
                    "error_subcode": meta_error.get("error_subcode"),
                    "message": meta_error.get("message"),
                    "fbtrace_id": meta_error.get("fbtrace_id"),
                    "url": url,
                }
            },
        )

    async def get_phone_number_details(self, *, access_token: str, phone_number_id: str) -> dict:
        """`GET /{phone_number_id}?fields=verified_name,display_phone_number,quality_rating`
        — the one call Phase 1A needs: proves the token actually has access
        to this phone number, and returns Meta's own display name/number so
        the connect flow never has to trust user-entered display values.
        """
        url = f"/{phone_number_id}"
        try:
            response = await self._http.get(
                url,
                params={"fields": "verified_name,display_phone_number,quality_rating"},
                headers={"Authorization": f"Bearer {access_token}"},
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            error = _meta_error(exc.response, secrets=(access_token,))
            self._log_error(url=url, response=exc.response, error=error)
            if _is_credentials_rejection(exc.response):
                raise WhatsAppCredentialsInvalidError(
                    f"WhatsApp credentials rejected (status={exc.response.status_code}): "
                    f"{_safe_whatsapp_error_detail(error)}"
                ) from exc
            raise ExternalServiceException(
                f"WhatsApp Cloud API request to {url} failed (status={exc.response.status_code}): "
                f"{_safe_whatsapp_error_detail(error)}"
            ) from exc
        except httpx.HTTPError as exc:
            logger.error("whatsapp_api.transport_error", extra={"url": url, "error": str(exc)})
            raise ExternalServiceException(f"WhatsApp Cloud API request to {url} failed: {exc}") from exc

        return response.json()

    async def send_text_message(
        self, *, access_token: str, phone_number_id: str, to: str, body: str
    ) -> dict:
        """`POST /{phone_number_id}/messages` — the free-form (session)
        text-message send, valid only within Meta's 24-hour customer-service
        window; Phase 1C does not pre-check that window itself (no template
        support exists yet to fall back to), so an out-of-window send simply
        surfaces as a sanitized Meta rejection, same as any other error here.

        Returns Meta's raw response (`{"messages": [{"id": "wamid...."}]}`)
        — a *successful* HTTP response only means Meta accepted the message
        for delivery, not that it was delivered; callers must not treat this
        as more than "sent" (see `ConversationMessageRepository`'s status
        model — delivery/read confirmation only ever arrives later, via the
        webhook status pipeline).
        """
        url = f"/{phone_number_id}/messages"
        try:
            response = await self._http.post(
                url,
                json={
                    "messaging_product": "whatsapp",
                    "to": to,
                    "type": "text",
                    "text": {"body": body},
                },
                headers={"Authorization": f"Bearer {access_token}"},
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            error = _meta_error(exc.response, secrets=(access_token, to), texts=(body,))
            self._log_error(url=url, response=exc.response, error=error)
            if _is_credentials_rejection(exc.response):
                raise WhatsAppCredentialsInvalidError(
                    f"WhatsApp credentials rejected (status={exc.response.status_code}): "
                    f"{_safe_whatsapp_error_detail(error)}"
                ) from exc
            raise ExternalServiceException(
                f"WhatsApp Cloud API request to {url} failed (status={exc.response.status_code}): "
                f"{_safe_whatsapp_error_detail(error)}"
            ) from exc
        except httpx.HTTPError as exc:
            logger.error("whatsapp_api.transport_error", extra={"url": url, "error": str(exc)})
            raise ExternalServiceException(f"WhatsApp Cloud API request to {url} failed: {exc}") from exc

        return response.json()

    # --- WABA subscription (WA-3) ---

    async def _meta_request(self, method: str, path: str, *, token: str, params: dict | None = None) -> dict:
        try:
            response = await self._http.request(
                method, path, params=params, headers={"Authorization": f"Bearer {token}"}
            )
        except httpx.HTTPError as exc:
            logger.error("whatsapp_api.transport_error", extra={"url": path, "error": type(exc).__name__})
            # `from None`: an httpx exception carries the request, whose URL can hold the inspected token.
            raise MetaRequestError(f"Meta could not be reached ({type(exc).__name__})") from None
        if response.is_error:
            code = meta_error_code(response)
            logger.error(
                "whatsapp_api.error",
                extra={"whatsapp_error": {"status": response.status_code, "error_code": code, "url": path}},
            )
            raise MetaRequestError(
                f"Meta refused the request (status={response.status_code}, code={code})",
                code=code,
                permanent=400 <= response.status_code < 500
                and response.status_code != 429
                and code not in RATE_LIMIT_ERROR_CODES,
            )
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise MetaRequestError("Meta sent an unreadable answer")
        return body

    async def inspect_token(self, access_token: str) -> TokenInfo | None:
        """What `access_token` is and may do, asked as Sendlo's own app. `None` if it belongs to another app: Meta
        only lets an app inspect its own tokens."""
        try:
            body = await self._meta_request(
                "GET",
                "/debug_token",
                token=f"{self._settings.meta_app_id}|{self._settings.meta_app_secret}",
                params={"input_token": access_token},
            )
        except MetaRequestError as exc:
            if exc.permanent and exc.code == _FOREIGN_APP_TOKEN_CODE:
                return None
            raise
        data = body.get("data")
        if not isinstance(data, dict) or "is_valid" not in data:
            raise MetaRequestError("Meta sent an unreadable answer")
        error = data.get("error") if isinstance(data.get("error"), dict) else {}
        return TokenInfo(
            app_id=str(data["app_id"]) if data.get("app_id") else None,
            is_valid=data["is_valid"] is True,
            scopes=frozenset(data.get("scopes") or ()),
            limited_to={
                entry["scope"]: frozenset(str(target) for target in entry["target_ids"])
                for entry in data.get("granular_scopes") or ()
                if entry.get("scope") and entry.get("target_ids")
            },
            error_code=error.get("code") if isinstance(error.get("code"), int) else None,
        )

    async def waba_has_phone_number(self, *, access_token: str, waba_id: str, phone_number_id: str) -> bool:
        params = {"fields": "id", "limit": "100"}
        while True:
            body = await self._meta_request(
                "GET", f"/{quote(waba_id, safe='')}/phone_numbers", token=access_token, params=params
            )
            if any(str(number.get("id")) == phone_number_id for number in body.get("data") or ()):
                return True
            paging = body.get("paging") or {}
            after = (paging.get("cursors") or {}).get("after")
            if not paging.get("next") or not after or after == params.get("after"):
                return False
            params = {**params, "after": after}

    async def is_app_subscribed(self, *, access_token: str, waba_id: str) -> bool:
        """`GET /{waba_id}/subscribed_apps`: does Meta list Sendlo's app?"""
        body = await self._meta_request(
            "GET", f"/{quote(waba_id, safe='')}/subscribed_apps", token=access_token
        )
        return any(
            str((entry.get("whatsapp_business_api_data") or {}).get("id")) == self.meta_app_id
            for entry in body.get("data") or ()
        )

    async def subscribe_app(self, *, access_token: str, waba_id: str) -> None:
        """`POST /{waba_id}/subscribed_apps`: Meta subscribes the app that ISSUED `access_token`, so check that first
        (`inspect_token`)."""
        await self._meta_request("POST", f"/{quote(waba_id, safe='')}/subscribed_apps", token=access_token)

    async def unsubscribe_app(self, *, access_token: str, waba_id: str) -> None:
        await self._meta_request("DELETE", f"/{quote(waba_id, safe='')}/subscribed_apps", token=access_token)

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

import httpx

from app.core.config import Settings
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import get_logger

logger = get_logger("whatsapp-service.whatsapp_client")

# The bearer token is sent as an `Authorization` header (never a URL query
# param, unlike some older Graph API examples) and `_log_error` never logs
# headers at all — so, unlike instagram-service/gmb-service's clients, there
# is nothing here that needs URL/header redaction.
_MAX_DIAGNOSTIC_LENGTH = 200


def _safe_whatsapp_error_detail(response: httpx.Response) -> str:
    """Meta's documented error shape is `{"error": {"code": ...,
    "message": ...}}` (same shape as every other Graph API product) —
    extracting just those two fields (and truncating) keeps a raised
    exception's message diagnostic without embedding the full raw response
    body, which the shared exception handler would otherwise log verbatim
    via `AppException.message`. Same extraction `_log_error` already does
    for its own log line, reused here so a raised exception's message never
    carries more than that log line does.
    """
    try:
        body = response.json()
    except ValueError:
        return "non-JSON response"
    meta_error = body.get("error", {}) if isinstance(body, dict) else {}
    if not isinstance(meta_error, dict):
        return "unexpected response shape"
    code = meta_error.get("code", "unknown_error")
    message = meta_error.get("message", "")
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


class WhatsAppClient:
    """Thin wrapper over the WhatsApp Cloud API."""

    def __init__(self, settings: Settings, *, http_client: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._http = http_client or httpx.AsyncClient(
            base_url=settings.whatsapp_graph_api_base_url, timeout=15.0
        )

    async def close(self) -> None:
        await self._http.aclose()

    def _log_error(self, *, url: str, response: httpx.Response) -> None:
        try:
            body = response.json()
        except ValueError:
            body = {"raw_text": response.text}
        meta_error = body.get("error", {}) if isinstance(body, dict) else {}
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
            self._log_error(url=url, response=exc.response)
            if _is_credentials_rejection(exc.response):
                raise WhatsAppCredentialsInvalidError(
                    f"WhatsApp credentials rejected (status={exc.response.status_code}): "
                    f"{_safe_whatsapp_error_detail(exc.response)}"
                ) from exc
            raise ExternalServiceException(
                f"WhatsApp Cloud API request to {url} failed (status={exc.response.status_code}): "
                f"{_safe_whatsapp_error_detail(exc.response)}"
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
            self._log_error(url=url, response=exc.response)
            if _is_credentials_rejection(exc.response):
                raise WhatsAppCredentialsInvalidError(
                    f"WhatsApp credentials rejected (status={exc.response.status_code}): "
                    f"{_safe_whatsapp_error_detail(exc.response)}"
                ) from exc
            raise ExternalServiceException(
                f"WhatsApp Cloud API request to {url} failed (status={exc.response.status_code}): "
                f"{_safe_whatsapp_error_detail(exc.response)}"
            ) from exc
        except httpx.HTTPError as exc:
            logger.error("whatsapp_api.transport_error", extra={"url": url, "error": str(exc)})
            raise ExternalServiceException(f"WhatsApp Cloud API request to {url} failed: {exc}") from exc

        return response.json()

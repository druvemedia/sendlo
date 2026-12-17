"""Phone OTP delivery via MSG91 — used purely as an SMS transport. We
generate, HMAC-hash, and verify the code ourselves (`OtpService`); MSG91's
own OTP-generation/verification endpoints are deliberately not used, so
verification logic stays identical between the email and phone channels.

Untested against the real MSG91 API in this environment (no live account
reachable from here); `tests/test_sms_sender.py` verifies this client
builds the right request using `respx`-mocked HTTP responses, same pattern
as `InstagramGraphClient`.

MSG91 documents `otp` and `mobile` for this endpoint as URL parameters only
(https://docs.msg91.com/otp/sendotp; the JSON body carries template
variables), so the request URL is itself a secret: it must never reach a log
line, an exception message or an exception chain. `httpx` puts it in both its
INFO log line and `HTTPStatusError`. See `sendlo_shared.logging.privacy` for
the logging side.
"""

import re
import time

import httpx

from app.core.config import Settings
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import get_logger
from sendlo_shared.logging.privacy import REDACTED, redact

logger = get_logger("auth-service.sms_sender")

_MSG91_OTP_URL = "https://control.msg91.com/api/v5/otp"
_MAX_DIAGNOSTIC_LENGTH = 200
_REQUEST_ID_RE = re.compile(r"[0-9A-Za-z-]{8,64}")


def _response_body(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _safe_msg91_error_detail(response: httpx.Response, *, phone: str, code: str, api_key: str) -> str:
    """MSG91's documented error shape is `{"type": "error", "message": ...}`
    (see `tests/test_sms_sender.py`'s mocked responses) — extracting just
    those two fields (and truncating) keeps the exception message
    diagnostic without embedding the full raw response body, which the
    shared exception handler would otherwise log verbatim via
    `AppException.message`. Same pattern as `razorpay_provider.py`'s
    `_safe_razorpay_error_detail`/`google_oauth_client.py`'s
    `_safe_google_error_detail`. MSG91 may quote what we sent, so the number
    (with or without its country code), the code and our key are removed first.
    """
    body = _response_body(response)
    if not body:
        return "unexpected response body"
    type_ = body.get("type", "unknown_error")
    message = body.get("message", "")
    if not isinstance(type_, str) or not isinstance(message, str):
        return "unexpected response body"
    detail = f"{type_}: {message}" if message else str(type_)
    digits = phone.lstrip("+")
    for secret in filter(None, (digits, digits[-10:], code, api_key)):
        detail = detail.replace(secret, REDACTED)
    return redact(detail)[:_MAX_DIAGNOSTIC_LENGTH]


def _mask_phone(phone: str) -> str:
    """Deterministic masking for logs: keeps a country-code-ish prefix and
    the last two digits (enough to spot "same recipient recurring" without
    exposing the dialable number), never the full number."""
    if len(phone) <= 5:
        return "***"
    return f"{phone[:3]}{'*' * (len(phone) - 5)}{phone[-2:]}"


class SmsSender:
    def __init__(self, settings: Settings, *, http_client: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._http = http_client or httpx.AsyncClient(timeout=15.0)

    async def close(self) -> None:
        await self._http.aclose()

    async def send_otp_sms(self, *, phone: str, code: str) -> None:
        """`phone` is E.164 (e.g. "+919876543210"); MSG91 wants it without
        the leading "+".

        Returns only if MSG91 said that it accepted the message. It reports
        many failures (unknown template, invalid auth key, ...) with HTTP
        200, so the status alone proves nothing: every answer other than an
        explicit `"type": "success"` raises, also one that can't be read.
        """
        mobile = phone.lstrip("+")
        started = time.perf_counter()
        response: httpx.Response | None = None
        error_type: str | None = None
        try:
            response = await self._http.post(
                _MSG91_OTP_URL,
                params={
                    "otp": code,
                    "mobile": mobile,
                    "sender": self._settings.msg91_sender_id,
                    "template_id": self._settings.msg91_template_id,
                },
                headers={"authkey": self._settings.msg91_api_key},
            )
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            error_type = type(exc).__name__

        diagnostics = {
            "phone": _mask_phone(phone),
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        }
        # Raised here, not inside an `except`, and without
        # `raise_for_status()`: an httpx exception kept as `__context__` would
        # carry the URL into every traceback.
        if response is None:
            logger.warning("sms_sender.transport_error", extra={**diagnostics, "error_type": error_type})
            raise ExternalServiceException(f"MSG91 request failed ({error_type})")

        diagnostics["status_code"] = response.status_code
        body = _response_body(response)
        if not response.is_success or body.get("type") != "success":
            detail = _safe_msg91_error_detail(
                response, phone=phone, code=code, api_key=self._settings.msg91_api_key
            )
            if not response.is_success:
                logger.warning("sms_sender.http_error", extra=diagnostics)
            elif body.get("type") == "error":
                logger.warning("sms_sender.provider_rejected", extra={**diagnostics, "provider_detail": detail})
            else:
                logger.warning("sms_sender.unexpected_response", extra={**diagnostics, "provider_detail": detail})
            raise ExternalServiceException(f"MSG91 request failed (status={response.status_code}): {detail}")
        request_id = str(body.get("request_id", ""))
        logger.info(
            "sms_sender.accepted",
            extra={
                **diagnostics,
                "provider_request_id": request_id if _REQUEST_ID_RE.fullmatch(request_id) else None,
            },
        )

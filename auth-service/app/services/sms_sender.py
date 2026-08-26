"""Phone OTP delivery via MSG91 — used purely as an SMS transport. We
generate, HMAC-hash, and verify the code ourselves (`OtpService`); MSG91's
own OTP-generation/verification endpoints are deliberately not used, so
verification logic stays identical between the email and phone channels.

Untested against the real MSG91 API in this environment (no live account
reachable from here); `tests/test_sms_sender.py` verifies this client
builds the right request using `respx`-mocked HTTP responses, same pattern
as `InstagramGraphClient`.
"""

import httpx

from app.core.config import Settings
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import get_logger

logger = get_logger("auth-service.sms_sender")

_MSG91_OTP_URL = "https://control.msg91.com/api/v5/otp"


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
        """
        try:
            response = await self._http.post(
                _MSG91_OTP_URL,
                params={
                    "otp": code,
                    "mobile": phone.lstrip("+"),
                    "sender": self._settings.msg91_sender_id,
                    "template_id": self._settings.msg91_template_id,
                },
                headers={"authkey": self._settings.msg91_api_key},
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            logger.warning(
                "sms_sender.http_error",
                extra={"phone": _mask_phone(phone), "status_code": exc.response.status_code},
            )
            raise ExternalServiceException(f"MSG91 request failed: {exc.response.text}") from exc
        except httpx.HTTPError as exc:
            logger.warning(
                "sms_sender.transport_error",
                extra={"phone": _mask_phone(phone), "error_type": type(exc).__name__},
            )
            raise ExternalServiceException(f"MSG91 request failed: {exc}") from exc

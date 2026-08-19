"""`EmailProvider` implementation using SMTP (`aiosmtplib`) — mirrors
auth-service's own `EmailSender._send` construction (`EmailMessage`,
`aiosmtplib.send(...)` with the same `hostname`/`port`/`username`/
`password`/`start_tls` shape), extended to multipart/alternative
(`set_content` for the plain-text part, `add_alternative(..., subtype=
"html")` for the HTML part) since auth-service's OTP/security notices are
plain-text-only but real templated notifications need both.

This is notification-service's OWN SMTP credential set (`app/core/
config.py`'s `smtp_*` fields) — a separate copy from auth-service's,
never a shared/imported client instance across the service boundary.
"""

from email.message import EmailMessage

import aiosmtplib

from app.core.config import Settings
from app.providers.base import ProviderResult
from sendlo_shared.logging import get_logger

logger = get_logger("notification-service.email_smtp_provider")

# aiosmtplib exception classes confirmed permanent (bad recipient/sender/
# credentials — retrying the same send will fail identically every time).
# Everything else under `aiosmtplib.SMTPException` (connection errors,
# timeouts, disconnects, generic data errors) is treated as transient.
_PERMANENT_EXCEPTIONS = (
    aiosmtplib.SMTPRecipientsRefused,
    aiosmtplib.SMTPRecipientRefused,
    aiosmtplib.SMTPSenderRefused,
    aiosmtplib.SMTPAuthenticationError,
)


class SmtpEmailProvider:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def is_configured(self) -> bool:
        """Gate 8 provider-health signal — same shape as `ApnsProvider`/
        `AndroidPushProvider`/`WebPushProvider`'s own `is_configured()`
        (public on all four, since a health-check route needs to call it
        from outside the provider class)."""
        return bool(self._settings.smtp_host and self._settings.smtp_from_email)

    async def send(self, *, to: str, subject: str, html_body: str, text_body: str) -> ProviderResult:
        message = EmailMessage()
        message["From"] = self._settings.smtp_from_email
        message["To"] = to
        message["Subject"] = subject
        message.set_content(text_body)
        message.add_alternative(html_body, subtype="html")

        try:
            await aiosmtplib.send(
                message,
                hostname=self._settings.smtp_host,
                port=self._settings.smtp_port,
                username=self._settings.smtp_username or None,
                password=self._settings.smtp_password or None,
                start_tls=self._settings.smtp_use_tls,
            )
        except _PERMANENT_EXCEPTIONS as exc:
            logger.warning("email_smtp_provider.permanent_failure", extra={"to": to, "error": str(exc)})
            return ProviderResult(success=False, error=str(exc), retryable=False)
        except aiosmtplib.SMTPException as exc:
            logger.warning("email_smtp_provider.transient_failure", extra={"to": to, "error": str(exc)})
            return ProviderResult(success=False, error=str(exc), retryable=True)

        # SMTP has no provider-assigned message id to report back (unlike
        # an API-based provider) — `provider_message_id` stays `None` here,
        # not a fabricated value.
        return ProviderResult(success=True)

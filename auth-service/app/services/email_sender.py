"""Email delivery for OTP codes and security notifications, via SMTP
(`aiosmtplib`). The only file that knows how to actually send an email —
if the SMTP provider ever changes, this is the one place that changes.

Untested against a real SMTP server in this environment (no live inbox to
receive into). The real network call is isolated in `_send` so tests can
monkeypatch it out entirely, same isolation shape as `InstagramGraphClient`.
"""

import aiosmtplib
from email.message import EmailMessage

from app.core.config import Settings
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import get_logger

logger = get_logger("auth-service.email_sender")


def _mask_email(email: str) -> str:
    """Deterministic masking for logs: keeps the first character of the
    local part and the full domain (enough to spot "same recipient
    recurring" or "every failure is @some-domain.com" patterns), never the
    full address. Same convention as `notification-service`'s
    `email_smtp_provider._mask_email`."""
    local, _, domain = email.partition("@")
    if not domain:
        return "***"
    return f"{local[:1]}***@{domain}"


class EmailSender:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def _send(self, *, to: str, subject: str, body: str) -> None:
        message = EmailMessage()
        message["From"] = self._settings.smtp_from_email
        message["To"] = to
        message["Subject"] = subject
        message.set_content(body)

        failure: str | None = None
        try:
            await aiosmtplib.send(
                message,
                hostname=self._settings.smtp_host,
                port=self._settings.smtp_port,
                username=self._settings.smtp_username or None,
                password=self._settings.smtp_password or None,
                start_tls=self._settings.smtp_use_tls,
            )
        except aiosmtplib.SMTPException as exc:
            # Not `str(exc)`: several `aiosmtplib.SMTPException` subclasses
            # (e.g. `SMTPRecipientRefused`/`SMTPSenderRefused`) carry the raw
            # recipient/sender address as an attribute their default repr
            # includes, which would defeat the masking below. `.code` (SMTP
            # status, when the subclass carries one) plus the exception's
            # class name is enough to diagnose without that risk.
            logger.warning(
                "email_sender.send_failed",
                extra={
                    "to": _mask_email(to),
                    "error_type": type(exc).__name__,
                    "smtp_status": getattr(exc, "code", None),
                },
            )
            failure = type(exc).__name__
        if failure is not None:
            # Raised outside the `except` so that the SMTP error, which can quote
            # the recipient, is neither in this message nor in its traceback.
            raise ExternalServiceException(f"Failed to send email ({failure})")

    async def send_otp_email(self, *, to: str, code: str) -> None:
        await self._send(
            to=to,
            subject="Your Sendlo verification code",
            body=f"Your verification code is {code}. It expires shortly — don't share it with anyone.",
        )

    async def send_security_notice(self, *, to: str, message: str) -> None:
        """Raises `ExternalServiceException` on failure just like
        `send_otp_email` — callers that consider this best-effort (see
        `AuthService`'s security-notice call sites) are responsible for
        catching it themselves; this method doesn't quietly swallow errors,
        since a caller that *does* care whether the notice was sent (e.g. a
        future admin resend action) shouldn't be denied that signal.
        """
        await self._send(to=to, subject="Sendlo security notice", body=message)

    async def send_notice(self, *, to: str, subject: str, body: str) -> None:
        """Sendlo V1.1.4 account-deletion notices (own subject per event).
        Raises `ExternalServiceException` on failure so the durable dispatcher
        can retry; the address is masked in the failure log by `_send`."""
        await self._send(to=to, subject=subject, body=body)

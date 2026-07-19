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


class EmailSender:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def _send(self, *, to: str, subject: str, body: str) -> None:
        message = EmailMessage()
        message["From"] = self._settings.smtp_from_email
        message["To"] = to
        message["Subject"] = subject
        message.set_content(body)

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
            logger.warning("email_sender.send_failed", extra={"to": to, "error": str(exc)})
            raise ExternalServiceException(f"Failed to send email: {exc}") from exc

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

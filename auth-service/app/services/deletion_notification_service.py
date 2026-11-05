"""Durable delivery of Sendlo V1.1.4 account-deletion notifications.

Rows in `auth.account_deletion_notifications` are created by
`AccountDeletionService._transitioned` in the same transaction as a WINNING
lifecycle transition (so: never for a lost race, at most once per
(request, event)). This dispatcher — driven each pass by admin-service's
account-deletion-worker through `POST /internal/deletion-requests/
notifications/dispatch` — delivers them:

1. claim due rows (SKIP LOCKED + lease; commit) so concurrent dispatchers
   never send the same notice;
2. render the email from the request row AT SEND TIME (current DB values,
   nothing stored) and send via the existing SMTP `EmailSender`;
3. record SENT, or FAILED with exponential backoff, or DEAD after
   `ACCOUNT_DELETION_NOTIFICATION_MAX_ATTEMPTS` (alerted via stats); each
   outcome committed individually, fenced on the claim token;
4. after a FINAL notice (COMPLETED / CANCELLED / REJECTED) is sent, null
   the encrypted contact copy on the request.

Safety: a COMPLETED notice can only exist if the request reached COMPLETED
(the only path is `complete`, which requires DELETING and is called by the
worker only when every cleanup step succeeded — impossible while the D6
customer-data step is BLOCKED). A row whose request is not in the status
its event claims is SKIPPED, never sent. Delivery is at-least-once: a crash
between the SMTP accept and the SENT commit can repeat one email.

Email only: MSG91 SMS requires a DLT-registered template per message type
and only the OTP template exists — deletion SMS needs one registered first.
Logs never contain addresses, bodies or codes.
"""

from app.core.config import Settings
from app.models.account_deletion_request import AccountDeletionNotification
from app.models.enums import DeletionRequestStatus
from app.repositories.account_deletion_request_repository import AccountDeletionRequestRepository
from app.services.deletion_copy import render_email
from app.services.email_sender import EmailSender
from sendlo_shared.logging import get_logger

logger = get_logger("auth-service.deletion_notification_service")

_FINAL_EVENTS = {"COMPLETED", "CANCELLED", "REJECTED"}
#: Statuses a request may be in for the event to still be true.
_VALID_STATUS = {
    "SUBMITTED": None,  # always true once submitted
    "APPROVED": None,
    "REJECTED": {DeletionRequestStatus.REJECTED.value},
    "CANCELLED": {DeletionRequestStatus.CANCELLED.value},
    "DELETING": {DeletionRequestStatus.DELETING.value, DeletionRequestStatus.COMPLETED.value},
    "COMPLETED": {DeletionRequestStatus.COMPLETED.value},
}


class DeletionNotificationService:
    def __init__(self, *, settings: Settings, request_repo: AccountDeletionRequestRepository, email_sender: EmailSender,
                 session) -> None:
        self._settings = settings
        self._requests = request_repo
        self._email = email_sender
        self._session = session

    def _backoff(self, attempts: int) -> int:
        return min(60 * 2 ** max(attempts - 1, 0), 6 * 3600)

    async def dispatch_due(self, *, limit: int = 50) -> dict[str, int]:
        claimed = await self._requests.claim_notifications(
            limit=limit, lease_seconds=self._settings.account_deletion_notification_lease_seconds
        )
        await self._session.commit()  # claims are durable before any email is sent
        result = {"sent": 0, "failed": 0, "dead": 0, "skipped": 0}
        for notification in claimed:
            outcome = await self._deliver(notification)
            result[outcome] += 1
            await self._session.commit()
        return result

    async def _deliver(self, notification: AccountDeletionNotification) -> str:
        request = await self._requests.get_by_id(notification.request_id)
        allowed = _VALID_STATUS.get(notification.event)
        if request is None or (allowed is not None and request.status not in allowed) or not request.notify_email:
            await self._requests.finish_notification(notification, status="SKIPPED", error_code="NOT_APPLICABLE")
            logger.info("deletion_notification.skipped", extra={"event": notification.event})
            return "skipped"

        subject, body = render_email(notification.event, request, self._settings)
        try:
            await self._email.send_notice(to=request.notify_email, subject=subject, body=body)
        except Exception as exc:  # noqa: BLE001 — any failure is retried, never treated as sent
            dead = notification.attempts >= self._settings.account_deletion_notification_max_attempts
            await self._requests.finish_notification(
                notification,
                status="DEAD" if dead else "FAILED",
                error_code=getattr(exc, "error_code", type(exc).__name__)[:50],
                retry_after_seconds=None if dead else self._backoff(notification.attempts),
            )
            logger.warning(
                "deletion_notification.send_failed",
                extra={"event": notification.event, "attempt": notification.attempts, "dead": dead,
                       "error_type": type(exc).__name__},
            )
            return "dead" if dead else "failed"

        await self._requests.finish_notification(notification, status="SENT")
        if notification.event in _FINAL_EVENTS:
            await self._requests.forget_contact(request.id)
        logger.info("deletion_notification.sent", extra={"event": notification.event})
        return "sent"

"""Unified Notifications Phase 2 (E2) — a failed SMTP send never stores or logs the provider's own error text.

aiosmtplib's exception messages carry the recipient and sender addresses, the server's raw reply and the SMTP
host. `SmtpEmailProvider` now reports only `smtp <category>: <ExceptionClass> (SMTP <code>)`; that value is what
reaches `notification_deliveries.last_error` (dispatch and admin test-send) and the dispatch logs. Retry
classification is unchanged.

Synthetic addresses and credentials only; `aiosmtplib.send` is replaced, so nothing is ever sent.
"""

import uuid
from datetime import datetime, timezone

import aiosmtplib
import pytest
from sqlalchemy import select

from app.core.config import Settings
from app.models.device_token import DeviceToken
from app.models.enums import Channel, DeliveryStatus, Platform, PreferenceTier, TemplateCategory, TemplateVersionStatus
from app.models.in_app_notification import InAppNotification
from app.models.notification_delivery import NotificationDelivery
from app.models.notification_template import NotificationTemplate
from app.models.notification_template_version import NotificationTemplateVersion
from app.providers.base import ProviderResult
from app.providers.email_smtp import SmtpEmailProvider, safe_smtp_error
from app.providers.in_app import DatabaseInAppProvider
from app.repositories.device_token_repository import DeviceTokenRepository
from app.repositories.in_app_notification_repository import InAppNotificationRepository
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from app.repositories.notification_template_repository import NotificationTemplateRepository
from app.repositories.notification_template_version_repository import NotificationTemplateVersionRepository
from app.services.delivery_dispatch_service import DeliveryDispatchService
from app.services.notification_template_service import NotificationTemplateService

RECIPIENT = "someone.e2@example.invalid"
SENDER = "sender.e2@example.invalid"
HOST = "smtp-e2.example.invalid"
SMTP_USER = "smtp-user-e2"
SMTP_PASSWORD = "e2-not-a-real-password"
SERVER_REPLY = "5.1.1 mailbox unavailable"
# Nothing from the exception text or the SMTP configuration may be stored or logged.
SENSITIVE = (RECIPIENT, SENDER, HOST, SMTP_USER, SMTP_PASSWORD, SERVER_REPLY, "example.invalid>", "@example.invalid")

_BACKOFF = [0, 60, 300, 1800, 7200]


def _provider() -> SmtpEmailProvider:
    return SmtpEmailProvider(
        Settings(
            _env_file=None, SMTP_HOST=HOST, SMTP_PORT=587, SMTP_USERNAME=SMTP_USER, SMTP_PASSWORD=SMTP_PASSWORD,
            SMTP_FROM_EMAIL=SENDER, SMTP_USE_TLS=True,
        )
    )


def _raising(exc: Exception):
    async def failing_send(message, **kwargs):
        raise exc

    return failing_send


def _assert_safe(text: str | None) -> None:
    assert text is not None
    for value in SENSITIVE:
        assert value not in text, value


def _assert_logs_safe(caplog) -> None:
    for record in caplog.records:
        dump = f"{record.getMessage()} {record.__dict__}"
        for value in (RECIPIENT, SENDER, HOST, SMTP_USER, SMTP_PASSWORD, SERVER_REPLY):
            assert value not in dump, (record.getMessage(), value)


def _recipient_refused() -> aiosmtplib.SMTPRecipientRefused:
    return aiosmtplib.SMTPRecipientRefused(550, f"{SERVER_REPLY} <{RECIPIENT}>", RECIPIENT)


# (exception, stored error, retryable): retryable is exactly what the provider returned before E2.
_CASES = [
    pytest.param(_recipient_refused(), "smtp rejected: SMTPRecipientRefused (SMTP 550)", False, id="recipient-refused"),
    pytest.param(
        aiosmtplib.SMTPRecipientsRefused([_recipient_refused()]), "smtp rejected: SMTPRecipientsRefused", False,
        id="recipients-refused",
    ),
    pytest.param(
        aiosmtplib.SMTPSenderRefused(553, f"sender <{SENDER}> not allowed", SENDER),
        "smtp rejected: SMTPSenderRefused (SMTP 553)", False, id="sender-refused",
    ),
    pytest.param(
        aiosmtplib.SMTPDataError(554, f"message for {RECIPIENT} rejected: {SERVER_REPLY}"),
        "smtp rejected: SMTPDataError (SMTP 554)", True, id="data-rejected",
    ),
    pytest.param(
        aiosmtplib.SMTPAuthenticationError(535, f"5.7.8 authentication failed for {SMTP_USER} / {SMTP_PASSWORD}"),
        "smtp authentication: SMTPAuthenticationError (SMTP 535)", False, id="authentication",
    ),
    pytest.param(
        aiosmtplib.SMTPConnectError(f"Error connecting to {HOST} on port 587 as {SMTP_USER}"),
        "smtp connection: SMTPConnectError", True, id="connect",
    ),
    pytest.param(
        aiosmtplib.SMTPConnectResponseError(554, f"{HOST} ESMTP not accepting mail from {SENDER}"),
        "smtp connection: SMTPConnectResponseError (SMTP 554)", True, id="connect-response",
    ),
    pytest.param(
        aiosmtplib.SMTPServerDisconnected(f"Unexpected EOF from {HOST}"),
        "smtp connection: SMTPServerDisconnected", True, id="disconnected",
    ),
    pytest.param(
        aiosmtplib.SMTPConnectTimeoutError(f"Timed out connecting to {HOST}"),
        "smtp timeout: SMTPConnectTimeoutError", True, id="connect-timeout",
    ),
    pytest.param(
        aiosmtplib.SMTPReadTimeoutError(f"Timed out waiting for {HOST} after DATA for {RECIPIENT}"),
        "smtp timeout: SMTPReadTimeoutError", True, id="read-timeout",
    ),
    pytest.param(
        aiosmtplib.SMTPHeloError(501, f"HELO rejected by {HOST}"), "smtp unknown: SMTPHeloError (SMTP 501)", True,
        id="helo",
    ),
    pytest.param(
        aiosmtplib.SMTPNotSupported(f"STARTTLS not supported by {HOST}"), "smtp unknown: SMTPNotSupported", True,
        id="not-supported",
    ),
    pytest.param(
        aiosmtplib.SMTPException(f"{SERVER_REPLY} for {RECIPIENT}"), "smtp unknown: SMTPException", True,
        id="generic",
    ),
]


# --- the provider ------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("exc", "expected", "retryable"), _CASES)
async def test_a_failed_send_reports_only_category_class_and_code(monkeypatch, caplog, exc, expected, retryable):
    monkeypatch.setattr("app.providers.email_smtp.aiosmtplib.send", _raising(exc))

    with caplog.at_level("DEBUG"):
        result = await _provider().send(to=RECIPIENT, subject="Subject", html_body="<p>body</p>", text_body="body")

    assert (result.success, result.error, result.retryable) == (False, expected, retryable)
    assert str(exc) not in result.error
    _assert_safe(result.error)
    _assert_logs_safe(caplog)
    record = next(r for r in caplog.records if r.getMessage().startswith("email_smtp_provider."))
    assert record.error_type == type(exc).__name__
    assert record.error_category == expected.split(":")[0].removeprefix("smtp ")


def test_a_code_that_is_not_a_real_smtp_reply_code_is_left_out():
    for code in (f"550 {RECIPIENT}", 99999, 42, True, None):
        exc = aiosmtplib.SMTPDataError(554, "rejected")
        exc.code = code
        assert safe_smtp_error(exc) == "smtp rejected: SMTPDataError"


def test_an_unknown_smtp_exception_class_is_named_safely_and_bounded():
    vendor_error = type("VendorError<" + RECIPIENT + ">" + "X" * 200, (aiosmtplib.SMTPException,), {})

    error = safe_smtp_error(vendor_error(f"{SERVER_REPLY} {RECIPIENT}"))

    assert error.startswith("smtp unknown: VendorError")
    assert "@" not in error and "<" not in error
    assert len(error) <= len("smtp unknown: ") + 64


@pytest.mark.asyncio
async def test_a_non_smtp_exception_still_propagates_unchanged(monkeypatch):
    # Not an SMTP failure: as before, the dispatch worker quarantines the row with the exception type only
    # (covered by test_unified_notifications_phase0_worker.py).
    monkeypatch.setattr("app.providers.email_smtp.aiosmtplib.send", _raising(RuntimeError(f"boom {RECIPIENT}")))

    with pytest.raises(RuntimeError):
        await _provider().send(to=RECIPIENT, subject="Subject", html_body="<p>body</p>", text_body="body")


# --- what reaches the database and the dispatch logs -------------------------------------------


class _Auth:
    async def get_contact_info(self, user_id):
        return {"email": RECIPIENT, "phone": None}


class _Push:
    def __init__(self) -> None:
        self.calls = 0

    async def send(self, *, credential, title, body, data):
        self.calls += 1
        return ProviderResult(success=True, provider_message_id="fake-1")


_CONTENT = {
    Channel.EMAIL: {"subject": "Hi {{n}}", "blocks": [{"type": "text", "text": "{{n}}"}]},
    Channel.IN_APP: {"title": "T {{n}}", "body": "B", "action_url": "/billing"},
    Channel.PUSH: {"title": "T {{n}}", "body": "B", "deep_link": "sendlo://billing"},
}


async def _pending(session, channel: Channel, *, attempts: int = 0) -> NotificationDelivery:
    key = f"e2_{channel.value.lower()}_{uuid.uuid4().hex[:8]}"
    template = await NotificationTemplateRepository(session).create(
        NotificationTemplate(
            notification_key=key, channel=channel, name="E2", category=TemplateCategory.AUTOMATION,
            preference_tier=PreferenceTier.OPTIONAL,
        )
    )
    version = await NotificationTemplateVersionRepository(session).create(
        NotificationTemplateVersion(
            template_id=template.id, version_number=1, status=TemplateVersionStatus.PUBLISHED,
            content=_CONTENT[channel], created_by=uuid.uuid4(),
        )
    )
    user_id, token_id = uuid.uuid4(), None
    if channel == Channel.PUSH:
        token = DeviceToken(
            user_id=user_id, platform=Platform.ANDROID, device_id=f"e2-{uuid.uuid4().hex[:8]}",
            credential={"registration_token": "e2-" + "x" * 30}, is_valid=True,
        )
        session.add(token)
        await session.flush()
        token_id = token.id
    delivery = await NotificationDeliveryRepository(session).create_if_not_duplicate(
        NotificationDelivery(
            notification_key=key, channel=channel, recipient_user_id=user_id, template_version_id=version.id,
            triggering_event_id=str(uuid.uuid4()), variables={"n": "1"}, device_token_id=token_id,
            status=DeliveryStatus.PENDING, attempts=attempts,
        )
    )
    # Claimed before any other PENDING row of its channel.
    delivery.created_at = datetime(2001, 1, 1, tzinfo=timezone.utc)
    await session.flush()
    return delivery


def _dispatcher(session, push: _Push | None = None) -> DeliveryDispatchService:
    return DeliveryDispatchService(
        settings=Settings(_env_file=None, NOTIFICATION_RETRY_BACKOFF_SECONDS=_BACKOFF, NOTIFICATIONS_PUSH_ENABLED=True, DEVICE_REGISTRATION_SESSION_CHECK_ENABLED=True),
        delivery_repo=NotificationDeliveryRepository(session),
        version_repo=NotificationTemplateVersionRepository(session),
        auth_client=_Auth(), email_provider=_provider(),
        in_app_provider=DatabaseInAppProvider(in_app_repo=InAppNotificationRepository(session)),
        device_token_repo=DeviceTokenRepository(session),
        push_providers={Platform.ANDROID: push or _Push()},
    )


@pytest.mark.asyncio
async def test_a_permanent_smtp_failure_stores_a_safe_reason_and_fails_as_before(db_session, monkeypatch, caplog):
    monkeypatch.setattr("app.providers.email_smtp.aiosmtplib.send", _raising(_recipient_refused()))
    delivery = await _pending(db_session, Channel.EMAIL)

    with caplog.at_level("DEBUG"):
        await _dispatcher(db_session).dispatch_batch(channel=Channel.EMAIL, limit=1)
    await db_session.refresh(delivery)

    assert (delivery.status, delivery.attempts, delivery.next_retry_at, delivery.provider) == (
        DeliveryStatus.FAILED, 1, None, "smtp"
    )
    assert delivery.failed_at is not None
    assert delivery.last_error == "smtp rejected: SMTPRecipientRefused (SMTP 550)"
    _assert_logs_safe(caplog)


@pytest.mark.asyncio
async def test_a_transient_smtp_failure_stores_a_safe_reason_and_retries_as_before(db_session, monkeypatch, caplog):
    monkeypatch.setattr(
        "app.providers.email_smtp.aiosmtplib.send",
        _raising(aiosmtplib.SMTPConnectError(f"Error connecting to {HOST} on port 587 as {SMTP_USER}")),
    )
    delivery = await _pending(db_session, Channel.EMAIL)

    with caplog.at_level("DEBUG"):
        await _dispatcher(db_session).dispatch_batch(channel=Channel.EMAIL, limit=1)
    await db_session.refresh(delivery)

    assert (delivery.status, delivery.attempts, delivery.failed_at) == (DeliveryStatus.PENDING, 1, None)
    assert delivery.next_retry_at is not None
    assert delivery.last_error == "smtp connection: SMTPConnectError"
    _assert_logs_safe(caplog)


@pytest.mark.asyncio
async def test_an_exhausted_transient_smtp_failure_fails_with_the_safe_reason(db_session, monkeypatch, caplog):
    monkeypatch.setattr(
        "app.providers.email_smtp.aiosmtplib.send",
        _raising(aiosmtplib.SMTPReadTimeoutError(f"Timed out waiting for {HOST} after DATA for {RECIPIENT}")),
    )
    delivery = await _pending(db_session, Channel.EMAIL, attempts=len(_BACKOFF) - 1)

    with caplog.at_level("DEBUG"):
        await _dispatcher(db_session).dispatch_batch(channel=Channel.EMAIL, limit=1)
    await db_session.refresh(delivery)

    assert (delivery.status, delivery.attempts, delivery.next_retry_at) == (DeliveryStatus.FAILED, len(_BACKOFF), None)
    assert delivery.last_error == "smtp timeout: SMTPReadTimeoutError"
    _assert_logs_safe(caplog)


@pytest.mark.asyncio
async def test_a_failing_email_does_not_affect_in_app_or_push(db_session, monkeypatch):
    monkeypatch.setattr(
        "app.providers.email_smtp.aiosmtplib.send",
        _raising(aiosmtplib.SMTPAuthenticationError(535, f"authentication failed for {SMTP_USER}")),
    )
    email = await _pending(db_session, Channel.EMAIL)
    in_app = await _pending(db_session, Channel.IN_APP)
    push_row = await _pending(db_session, Channel.PUSH)
    push = _Push()
    dispatcher = _dispatcher(db_session, push)

    for channel in (Channel.EMAIL, Channel.IN_APP, Channel.PUSH):
        await dispatcher.dispatch_batch(channel=channel, limit=1)
    for row in (email, in_app, push_row):
        await db_session.refresh(row)

    assert (email.status, email.last_error) == (
        DeliveryStatus.FAILED, "smtp authentication: SMTPAuthenticationError (SMTP 535)"
    )
    assert (in_app.status, in_app.last_error) == (DeliveryStatus.SENT, None)
    assert (push_row.status, push_row.last_error) == (DeliveryStatus.SENT, None)
    assert push.calls == 1
    assert await db_session.scalar(select(InAppNotification.id).where(InAppNotification.delivery_id == in_app.id))


@pytest.mark.asyncio
async def test_an_admin_test_send_failure_stores_only_the_safe_reason(db_session, monkeypatch):
    monkeypatch.setattr("app.providers.email_smtp.aiosmtplib.send", _raising(_recipient_refused()))
    service = NotificationTemplateService(
        template_repo=NotificationTemplateRepository(db_session),
        version_repo=NotificationTemplateVersionRepository(db_session),
        delivery_repo=NotificationDeliveryRepository(db_session),
        email_provider=_provider(),
    )
    template = await service.create_template(
        notification_key=f"e2_test_send_{uuid.uuid4().hex[:8]}", channel=Channel.EMAIL, name="E2",
        category=TemplateCategory.SYSTEM, preference_tier=PreferenceTier.OPTIONAL,
    )
    version = await service.create_version(
        template_id=template.id, content={"subject": "Hi", "blocks": []}, created_by=uuid.uuid4()
    )
    await service.publish_version(template_id=template.id, version_id=version.id)

    delivery = await service.test_send(
        template_id=template.id, admin_user_id=uuid.uuid4(), to_email=RECIPIENT, variables={}
    )

    assert (delivery.status, delivery.attempts) == (DeliveryStatus.FAILED, 1)
    assert delivery.last_error == "smtp rejected: SMTPRecipientRefused (SMTP 550)"
    _assert_safe(delivery.last_error)

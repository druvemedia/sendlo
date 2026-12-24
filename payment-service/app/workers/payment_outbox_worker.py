"""The transactional outbox worker: the only thing that turns a stored
`payment.webhook_events` row into published domain events. Exact
`run_once`/`run_forever` shape of `webhook-service/app/workers/outbox_worker.py`.

Dispatches by the webhook's own `event_type` string to a handler, each of
which returns the domain event(s) to publish (possibly none, for a guarded
idempotent no-op or a pure internal read-model sync like `invoice.paid`).
Handlers construct their own repos/services from the worker's own session —
this file is the orchestration layer between the raw webhook row and the
service layer, same role as webhook-service's `_resolve_account`/
`_process_event`.
"""

import asyncio
import contextlib
import uuid
from datetime import datetime, timedelta, timezone

from app.core.config import Settings, get_settings
from app.core.rabbitmq import event_publisher, rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from app.models.webhook_event import WebhookEvent
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.invoice_repository import InvoiceRepository
from app.repositories.payment_repository import PaymentRepository
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.repositories.webhook_event_repository import WebhookEventRepository
from app.services.invoice_service import InvoiceService
from app.services.payment_service import PaymentService
from app.services.razorpay_provider import RazorpayProvider
from app.services.subscription_service import SubscriptionService
from sendlo_shared.event_bus import BaseEvent
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.logging.privacy import stored_error_text
from sendlo_shared.utils import capped_exponential_backoff_seconds, utcnow
from sendlo_shared.worker_shutdown import run_worker, shutdown_requested, shutdown_sleep, until_shutdown

logger = get_logger("payment-service.payment_outbox_worker")


def _entity(payload: dict, name: str) -> dict:
    return payload.get("payload", {}).get(name, {}).get("entity", {})


def _from_unix(ts: int | None) -> datetime | None:
    return datetime.fromtimestamp(ts, tz=timezone.utc) if ts is not None else None


def _build_subscription_service(session, *, razorpay: RazorpayProvider) -> SubscriptionService:
    return SubscriptionService(
        plan_repo=PlanRepository(session),
        subscription_repo=SubscriptionRepository(session),
        audit_log_repo=AuditLogRepository(session),
        razorpay=razorpay,
        event_publisher=event_publisher,
        settings=get_settings(),
    )


# ----------------------------------------------------------------------
# Per-webhook-type handlers. Each returns `list[BaseEvent]` (possibly
# empty) for `_process_event` to publish.
# ----------------------------------------------------------------------
async def _handle_payment_captured(payload: dict, *, session, razorpay: RazorpayProvider) -> list[BaseEvent]:
    payment_service = PaymentService(
        payment_repo=PaymentRepository(session), audit_log_repo=AuditLogRepository(session)
    )
    event = await payment_service.record_captured(payload=payload)
    if event is None:
        return []

    events: list[BaseEvent] = [event]
    if event.subscription_id:
        # This captured payment is linked to a Subscription — reachable
        # only for a MANUAL row (see `_checkout_manual`/`create_manual_renewal`
        # in CheckoutService; AUTO's own subscription charges arrive via the
        # separate `subscription.charged` webhook / `_handle_subscription_charged`
        # below, never through here). Whether this is the first payment
        # (activation) or a later one (renewal) is decided inside
        # `handle_manual_payment_captured` from the subscription's own
        # current status — this call site doesn't need to know which.
        subscription_service = _build_subscription_service(session, razorpay=razorpay)
        manual_events = await subscription_service.handle_manual_payment_captured(
            subscription_id=uuid.UUID(event.subscription_id),
            payment_id=uuid.UUID(event.payment_id),
            plan_id=uuid.UUID(event.plan_id),
            amount=event.amount,
            currency=event.currency,
        )
        events.extend(manual_events)
    return events


async def _handle_payment_failed(payload: dict, *, session, razorpay: RazorpayProvider) -> list[BaseEvent]:
    payment_service = PaymentService(
        payment_repo=PaymentRepository(session), audit_log_repo=AuditLogRepository(session)
    )
    event = await payment_service.record_failed(payload=payload)
    return [event] if event else []


async def _handle_subscription_authenticated(payload: dict, *, session, razorpay: RazorpayProvider) -> list[BaseEvent]:
    provider_subscription_id = _entity(payload, "subscription").get("id")
    if not provider_subscription_id:
        return []
    subscription_service = _build_subscription_service(session, razorpay=razorpay)
    return await subscription_service.mark_authenticated(provider_subscription_id=provider_subscription_id)


async def _handle_subscription_activated(payload: dict, *, session, razorpay: RazorpayProvider) -> list[BaseEvent]:
    entity = _entity(payload, "subscription")
    provider_subscription_id = entity.get("id")
    if not provider_subscription_id:
        return []
    subscription_service = _build_subscription_service(session, razorpay=razorpay)
    return await subscription_service.mark_activated(
        provider_subscription_id=provider_subscription_id,
        current_period_end=_from_unix(entity.get("current_end")),
    )


async def _handle_subscription_charged(payload: dict, *, session, razorpay: RazorpayProvider) -> list[BaseEvent]:
    """Razorpay's `subscription.charged` webhook embeds both a `subscription`
    and a `payment` entity — the payment side creates a brand-new `Payment`
    row (it never went through `CheckoutService`), and the subscription side
    advances `current_period_end`/publishes `SubscriptionRenewedEvent`
    (guarded to skip cycle-1, handled by `.authenticated`/`.activated`
    instead — see `SubscriptionService.mark_renewed`).
    """
    subscription_entity = _entity(payload, "subscription")
    provider_subscription_id = subscription_entity.get("id")
    if not provider_subscription_id:
        return []

    subscription_repo = SubscriptionRepository(session)
    subscription = await subscription_repo.get_by_provider_subscription_id(provider_subscription_id)
    if subscription is None:
        raise ValueError(f"No local subscription found for provider_subscription_id={provider_subscription_id!r}")

    payment_service = PaymentService(
        payment_repo=PaymentRepository(session), audit_log_repo=AuditLogRepository(session)
    )
    payment_event = await payment_service.record_subscription_charge(subscription=subscription, payload=payload)

    subscription_service = _build_subscription_service(session, razorpay=razorpay)
    renewal_events = await subscription_service.mark_renewed(
        provider_subscription_id=provider_subscription_id,
        payment_id=uuid.UUID(payment_event.payment_id),
        amount=payment_event.amount,
        currency=payment_event.currency,
        current_period_end=_from_unix(subscription_entity.get("current_end")),
    )
    return [payment_event, *renewal_events]


async def _handle_subscription_cancelled(payload: dict, *, session, razorpay: RazorpayProvider) -> list[BaseEvent]:
    provider_subscription_id = _entity(payload, "subscription").get("id")
    if not provider_subscription_id:
        return []
    subscription_service = _build_subscription_service(session, razorpay=razorpay)
    return await subscription_service.mark_cancelled(
        provider_subscription_id=provider_subscription_id, cancelled_at=utcnow()
    )


async def _handle_subscription_expired(payload: dict, *, session, razorpay: RazorpayProvider) -> list[BaseEvent]:
    """Shared handler for both `subscription.completed` and
    `subscription.halted` — both mean Razorpay has given up on this
    subscription entirely."""
    provider_subscription_id = _entity(payload, "subscription").get("id")
    if not provider_subscription_id:
        return []
    subscription_service = _build_subscription_service(session, razorpay=razorpay)
    return await subscription_service.mark_expired(
        provider_subscription_id=provider_subscription_id, expired_at=utcnow()
    )


async def _handle_subscription_pending(payload: dict, *, session, razorpay: RazorpayProvider) -> list[BaseEvent]:
    provider_subscription_id = _entity(payload, "subscription").get("id")
    if not provider_subscription_id:
        return []
    subscription_service = _build_subscription_service(session, razorpay=razorpay)
    return await subscription_service.mark_past_due(provider_subscription_id=provider_subscription_id)


async def _handle_payment_refunded(payload: dict, *, session, razorpay: RazorpayProvider) -> list[BaseEvent]:
    payment_service = PaymentService(
        payment_repo=PaymentRepository(session), audit_log_repo=AuditLogRepository(session)
    )
    event = await payment_service.record_refunded(payload=payload)
    return [event] if event else []


async def _handle_payment_disputed(payload: dict, *, session, razorpay: RazorpayProvider) -> list[BaseEvent]:
    payment_service = PaymentService(
        payment_repo=PaymentRepository(session), audit_log_repo=AuditLogRepository(session)
    )
    event = await payment_service.record_disputed(payload=payload)
    return [event] if event else []


async def _handle_invoice_paid(payload: dict, *, session, razorpay: RazorpayProvider) -> list[BaseEvent]:
    invoice_service = InvoiceService(
        invoice_repo=InvoiceRepository(session),
        subscription_repo=SubscriptionRepository(session),
        payment_repo=PaymentRepository(session),
    )
    await invoice_service.upsert_from_payload(payload=payload)
    return []


# "refund.processed" and "payment.dispute.created" are Razorpay's
# documented event-type strings for these webhooks — NOT independently
# re-confirmed against a real Razorpay test-mode refund/dispute in this
# session (flagged in the plan's "Items Requiring Live Verification" list).
# `_process_event`'s unrecognized-event-type path is SILENT (marks
# PUBLISHED, logs at info level, no error) — if either string is wrong,
# refunds/disputes will vanish with no alert. Verify against a real
# `webhook_events.event_type` row before trusting this in production.
_HANDLERS = {
    "payment.captured": _handle_payment_captured,
    "payment.failed": _handle_payment_failed,
    "refund.processed": _handle_payment_refunded,
    "payment.dispute.created": _handle_payment_disputed,
    "subscription.authenticated": _handle_subscription_authenticated,
    "subscription.activated": _handle_subscription_activated,
    "subscription.charged": _handle_subscription_charged,
    "subscription.cancelled": _handle_subscription_cancelled,
    "subscription.completed": _handle_subscription_expired,
    "subscription.halted": _handle_subscription_expired,
    "subscription.pending": _handle_subscription_pending,
    "invoice.paid": _handle_invoice_paid,
}


async def _handle_failure(
    event: WebhookEvent, *, event_repo: WebhookEventRepository, settings: Settings, error: str
) -> None:
    attempt_number = event.publish_attempts + 1
    if attempt_number >= settings.outbox_max_publish_attempts:
        await event_repo.mark_failed(event, error=error)
        logger.error(
            "outbox.failed_permanently",
            extra={"event_id": str(event.id), "attempts": attempt_number, "error": error},
        )
        return

    delay = capped_exponential_backoff_seconds(attempt_number)
    await event_repo.schedule_retry(event, error=error, next_retry_at=utcnow() + timedelta(seconds=delay))
    logger.warning(
        "outbox.retry_scheduled",
        extra={"event_id": str(event.id), "attempt": attempt_number, "retry_in_seconds": delay},
    )


async def _process_event(
    event: WebhookEvent,
    *,
    session,
    event_repo: WebhookEventRepository,
    settings: Settings,
    razorpay: RazorpayProvider,
) -> None:
    handler = _HANDLERS.get(event.event_type)
    if handler is None:
        await event_repo.mark_published(event)
        logger.info("outbox.unhandled_event_type", extra={"event_id": str(event.id), "event_type": event.event_type})
        return

    try:
        domain_events = await handler(event.payload, session=session, razorpay=razorpay)
    except Exception as exc:  # noqa: BLE001 - genuinely want to catch/record any handler failure
        await _handle_failure(event, event_repo=event_repo, settings=settings, error=stored_error_text(exc))
        return

    try:
        for domain_event in domain_events:
            await event_publisher.publish(domain_event)
    except Exception as exc:  # noqa: BLE001 - genuinely want to catch/record any publish failure
        await _handle_failure(event, event_repo=event_repo, settings=settings, error=stored_error_text(exc))
        return

    await event_repo.mark_published(event)
    logger.info(
        "outbox.published",
        extra={"event_id": str(event.id), "event_type": event.event_type, "domain_events": len(domain_events)},
    )


async def run_once(*, settings: Settings | None = None, razorpay: RazorpayProvider | None = None) -> int:
    """Process one batch of due PENDING webhook events. Returns how many
    were attempted. Split out from `run_forever` so tests can drive exactly
    one pass deterministically."""
    settings = settings or get_settings()
    owns_razorpay = razorpay is None
    razorpay = razorpay or RazorpayProvider(settings)

    try:
        async with database.session_scope() as session:
            event_repo = WebhookEventRepository(session)
            due_events = await event_repo.list_due(limit=settings.outbox_batch_size)

            for event in until_shutdown(due_events):
                await _process_event(
                    event, session=session, event_repo=event_repo, settings=settings, razorpay=razorpay
                )
                # One commit per event: a shutdown that cuts off a later one must not undo this one.
                await session.commit()

            return len(due_events)
    finally:
        if owns_razorpay:
            await razorpay.close()


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.payment-outbox-worker", settings.log_level, protect_credentials=True)

    razorpay = RazorpayProvider(settings)
    await rabbitmq_client.connect()
    heartbeat_task = asyncio.create_task(run_heartbeat(is_healthy=rabbitmq_client.check_connection))
    logger.info("payment_outbox_worker.started", extra={"poll_interval": settings.outbox_poll_interval_seconds})

    try:
        while not shutdown_requested():
            try:
                processed = await run_once(settings=settings, razorpay=razorpay)
            except Exception:
                logger.exception(
                    "payment_outbox_worker.run_once_failed",
                    extra={"poll_interval": settings.outbox_poll_interval_seconds},
                )
                await shutdown_sleep(settings.outbox_poll_interval_seconds)
                continue
            if processed == 0:
                await shutdown_sleep(settings.outbox_poll_interval_seconds)
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await razorpay.close()
        await rabbitmq_client.close()
        await redis_client.close()
        await database.dispose()


if __name__ == "__main__":
    run_worker(run_forever)

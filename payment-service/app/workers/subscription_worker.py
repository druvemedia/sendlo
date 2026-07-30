"""Safety-net reconciliation sweeps for subscriptions. The primary
mechanism for every state transition is always the webhook ->
`payment_outbox_worker` path; this worker only acts when something's been
stuck past a grace period:

  1. Missed-webhook reconciliation: `PENDING`/`TRIAL`/`PAST_DUE` rows whose
     `updated_at` is older than the grace window get a `fetch_subscription`
     double-check against Razorpay's own authoritative status.
  2. Period-end cancellation enforcement: rows flagged `cancel_at_period_end`
     whose period has actually ended — Razorpay was never told to stop
     auto-renewing (see `SubscriptionService`'s corrected cancel/resume
     design), so tell it now, immediately.
"""

import asyncio
import contextlib
from datetime import timedelta

from app.core.config import Settings, get_settings
from app.core.rabbitmq import event_publisher, rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from app.models.subscription import Subscription
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.services.razorpay_provider import RazorpayProvider
from app.services.subscription_service import SubscriptionService
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("payment-service.subscription_worker")


def _build_subscription_service(session, *, razorpay: RazorpayProvider) -> SubscriptionService:
    return SubscriptionService(
        plan_repo=PlanRepository(session),
        subscription_repo=SubscriptionRepository(session),
        audit_log_repo=AuditLogRepository(session),
        razorpay=razorpay,
        event_publisher=event_publisher,
        settings=get_settings(),
    )


async def _reconcile_stuck_subscription(
    subscription: Subscription, *, subscription_service: SubscriptionService, razorpay: RazorpayProvider
) -> None:
    razorpay_sub = await razorpay.fetch_subscription(provider_subscription_id=subscription.provider_subscription_id)
    razorpay_status = razorpay_sub.get("status")

    if razorpay_status == "active":
        events = await subscription_service.mark_activated(
            provider_subscription_id=subscription.provider_subscription_id, current_period_end=None
        )
    elif razorpay_status == "cancelled":
        events = await subscription_service.mark_cancelled(
            provider_subscription_id=subscription.provider_subscription_id, cancelled_at=utcnow()
        )
    elif razorpay_status in ("completed", "expired", "halted"):
        events = await subscription_service.mark_expired(
            provider_subscription_id=subscription.provider_subscription_id, expired_at=utcnow()
        )
    else:
        logger.info(
            "subscription_worker.no_action",
            extra={"subscription_id": str(subscription.id), "razorpay_status": razorpay_status},
        )
        return

    for event in events:
        await event_publisher.publish(event)
    logger.info(
        "subscription_worker.reconciled",
        extra={"subscription_id": str(subscription.id), "razorpay_status": razorpay_status},
    )


async def run_once(*, settings: Settings | None = None, razorpay: RazorpayProvider | None = None) -> int:
    """One sweep pass. Returns how many subscriptions were touched. Split
    from `run_forever` so tests can drive exactly one pass deterministically.
    """
    settings = settings or get_settings()
    owns_razorpay = razorpay is None
    razorpay = razorpay or RazorpayProvider(settings)
    touched = 0

    try:
        async with database.session_scope() as session:
            subscription_repo = SubscriptionRepository(session)
            subscription_service = _build_subscription_service(session, razorpay=razorpay)

            grace_cutoff = utcnow() - timedelta(minutes=settings.subscription_reconcile_grace_minutes)
            for subscription in await subscription_repo.list_stuck_for_reconciliation(older_than=grace_cutoff):
                await _reconcile_stuck_subscription(
                    subscription, subscription_service=subscription_service, razorpay=razorpay
                )
                touched += 1

            for subscription in await subscription_repo.list_pending_cancellation_due(now=utcnow()):
                events = await subscription_service.enforce_period_end_cancellation(subscription=subscription)
                for event in events:
                    await event_publisher.publish(event)
                touched += 1
                logger.info(
                    "subscription_worker.period_end_cancelled", extra={"subscription_id": str(subscription.id)}
                )

        return touched
    finally:
        if owns_razorpay:
            await razorpay.close()


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.subscription-worker", settings.log_level)

    razorpay = RazorpayProvider(settings)
    heartbeat_task = asyncio.create_task(run_heartbeat())
    await rabbitmq_client.connect()
    logger.info(
        "subscription_worker.started", extra={"poll_interval": settings.subscription_worker_poll_interval_seconds}
    )

    try:
        while True:
            await run_once(settings=settings, razorpay=razorpay)
            await asyncio.sleep(settings.subscription_worker_poll_interval_seconds)
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await razorpay.close()
        await rabbitmq_client.close()
        await redis_client.close()
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(run_forever())

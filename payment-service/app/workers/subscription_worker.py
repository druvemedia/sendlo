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

import app.core.account_restriction as account_restriction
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
from sendlo_shared.account_restrictions import RestrictionUnknown
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.utils import utcnow
from sendlo_shared.worker_shutdown import run_worker, shutdown_requested, shutdown_sleep, until_shutdown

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
            for subscription in until_shutdown(
                await subscription_repo.list_stuck_for_reconciliation(older_than=grace_cutoff)
            ):
                # A single row's Razorpay call failing (e.g. the provider
                # genuinely doesn't recognize this provider_subscription_id
                # anymore — a real, observed case, not hypothetical) must
                # not abort the whole sweep pass, let alone crash the
                # worker process — every other stuck row still needs its
                # own chance to reconcile this pass.
                try:
                    await _reconcile_stuck_subscription(
                        subscription, subscription_service=subscription_service, razorpay=razorpay
                    )
                except ExternalServiceException as exc:
                    logger.warning(
                        "subscription_worker.reconcile_failed",
                        extra={"subscription_id": str(subscription.id), "error": str(exc)},
                    )
                    continue
                except RestrictionUnknown:
                    # H1 (2026-11-25): activating this row needs the owner's account-restriction state, which can't
                    # be established right now (auth-service unreachable / no trusted snapshot). Fail closed for
                    # THIS row only: it is not activated and not touched (still PENDING), and is reconsidered on
                    # the next pass. It must never abort the pass — the period-end cancellation, MANUAL grace and
                    # plan-change sweeps below still run. The exception text carries the user id, so it is not
                    # logged; the subscription id is enough to diagnose.
                    logger.warning(
                        "subscription_worker.reconcile_deferred_restriction_unknown",
                        extra={"subscription_id": str(subscription.id)},
                    )
                    continue
                touched += 1

            for subscription in until_shutdown(
                await subscription_repo.list_pending_cancellation_due(now=utcnow())
            ):
                try:
                    events = await subscription_service.enforce_period_end_cancellation(subscription=subscription)
                except ExternalServiceException as exc:
                    logger.warning(
                        "subscription_worker.period_end_cancel_failed",
                        extra={"subscription_id": str(subscription.id), "error": str(exc)},
                    )
                    continue
                for event in events:
                    await event_publisher.publish(event)
                touched += 1
                logger.info(
                    "subscription_worker.period_end_cancelled", extra={"subscription_id": str(subscription.id)}
                )

            # Payment Service 2.0: a MANUAL checkout order that was created
            # but never paid — no webhook is ever coming for it (there was
            # never a Razorpay Subscription object), so it needs its own
            # sweep rather than the AUTO reconciliation above.
            abandon_cutoff = utcnow() - timedelta(minutes=settings.manual_checkout_abandon_minutes)
            for subscription in until_shutdown(
                await subscription_repo.list_manual_pending_abandoned(older_than=abandon_cutoff)
            ):
                # Same per-item isolation as the Razorpay-calling sweeps
                # above: this sweep makes no external call, but a bad row
                # (an unexpected state, a race with a concurrent webhook)
                # must not abort the rest of this pass either.
                try:
                    events = await subscription_service.mark_manual_abandoned(subscription)
                except Exception as exc:
                    logger.warning(
                        "subscription_worker.manual_abandoned_failed",
                        extra={"subscription_id": str(subscription.id), "error": str(exc)},
                    )
                    continue
                for event in events:
                    await event_publisher.publish(event)
                touched += 1
                logger.info(
                    "subscription_worker.manual_abandoned", extra={"subscription_id": str(subscription.id)}
                )

            # Payment Service 2.0, Phase 4: grace period. Both sweeps are
            # MANUAL-only — Sendlo is the sole authority for a MANUAL row's
            # timing (see `SubscriptionService.enter_manual_grace`/
            # `mark_manual_expired_after_grace`'s docstrings for why AUTO's
            # equivalent transitions stay webhook-driven instead).
            now = utcnow()
            for subscription in until_shutdown(
                await subscription_repo.list_manual_active_period_ended(now=now)
            ):
                try:
                    events = await subscription_service.enter_manual_grace(subscription)
                except Exception as exc:
                    logger.warning(
                        "subscription_worker.manual_grace_start_failed",
                        extra={"subscription_id": str(subscription.id), "error": str(exc)},
                    )
                    continue
                for event in events:
                    await event_publisher.publish(event)
                touched += 1
                logger.info(
                    "subscription_worker.manual_grace_started",
                    extra={"subscription_id": str(subscription.id), "grace_until": subscription.grace_until.isoformat()},
                )

            for subscription in until_shutdown(
                await subscription_repo.list_manual_grace_expired(now=now)
            ):
                try:
                    events = await subscription_service.mark_manual_expired_after_grace(subscription)
                except Exception as exc:
                    logger.warning(
                        "subscription_worker.manual_grace_expiry_failed",
                        extra={"subscription_id": str(subscription.id), "error": str(exc)},
                    )
                    continue
                for event in events:
                    await event_publisher.publish(event)
                touched += 1
                logger.info(
                    "subscription_worker.manual_grace_expired", extra={"subscription_id": str(subscription.id)}
                )

            # Payment Service 2.0, Phase 5: an AUTO subscription with a
            # scheduled plan change whose period has now ended — cancel the
            # old Razorpay subscription for real and create a new one for
            # the pending plan. A Razorpay-call failure here gets the same
            # per-item isolation as the reconciliation sweep above (a bad
            # row must never block every other subscription's own sweep).
            # H1 (2026-11-25): a due plan change creates a NEW Razorpay subscription (a new mandate) — never for a
            # restricted owner (their mandates are being cancelled by the account deletion), and nothing at all
            # while restriction state is unknown (fail closed; retried next pass).
            restricted = await account_restriction.restriction_gate.restricted_set()
            if restricted is None:
                logger.warning("subscription_worker.plan_change_deferred_restriction_unknown")
            for subscription in until_shutdown(
                await subscription_repo.list_auto_plan_change_due(now=now)
            ):
                if restricted is None or str(subscription.user_id) in restricted:
                    if restricted is not None:
                        logger.info(
                            "subscription_worker.plan_change_skipped_account_restricted",
                            extra={"subscription_id": str(subscription.id)},
                        )
                    continue
                try:
                    events = await subscription_service.apply_auto_plan_change(subscription)
                except ExternalServiceException as exc:
                    logger.warning(
                        "subscription_worker.plan_change_failed",
                        extra={"subscription_id": str(subscription.id), "error": str(exc)},
                    )
                    continue
                for event in events:
                    await event_publisher.publish(event)
                touched += 1
                # Razorpay already has the new subscription: a shutdown that cuts off a later row must not undo this one.
                await session.commit()
                logger.info(
                    "subscription_worker.auto_plan_changed", extra={"subscription_id": str(subscription.id)}
                )

        return touched
    finally:
        if owns_razorpay:
            await razorpay.close()


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.subscription-worker", settings.log_level, protect_credentials=True)

    razorpay = RazorpayProvider(settings)
    await rabbitmq_client.connect()
    heartbeat_task = asyncio.create_task(run_heartbeat(is_healthy=rabbitmq_client.check_connection))
    logger.info(
        "subscription_worker.started", extra={"poll_interval": settings.subscription_worker_poll_interval_seconds}
    )

    try:
        while not shutdown_requested():
            try:
                await run_once(settings=settings, razorpay=razorpay)
            except Exception:
                logger.exception(
                    "subscription_worker.run_once_failed",
                    extra={"poll_interval": settings.subscription_worker_poll_interval_seconds},
                )
            await shutdown_sleep(settings.subscription_worker_poll_interval_seconds)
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

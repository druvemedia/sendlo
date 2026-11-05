"""`account-deletion-worker` — Sendlo V1.1.2 process entry point
(`python -m app.workers.account_deletion_worker`). All logic lives in
`app/services/account_deletion_worker_service.py`; this module only owns
the process lifecycle, following the existing worker conventions
(gmb-service `post_schedule_worker`): a SIGTERM trap, the filesystem
heartbeat gated on DB connectivity (Docker healthcheck), one pass at a
time, and an interruptible sleep between passes.

Graceful shutdown: SIGTERM sets the shutdown event. The worker never
abandons a step mid-call — the in-flight purge call finishes and its
outcome is recorded, no further step starts, the claim is released, the
heartbeat row is marked stopped, then the process exits. A hard kill
(SIGKILL, OOM, host loss) is covered by the lease: the claim expires by
the DB clock and another instance takes over under a new token.

Safe to run several instances: claims use FOR UPDATE SKIP LOCKED and every
write is fenced on the claim token.
"""

import asyncio
import contextlib
import os
import signal
import socket
import uuid

from app.clients.analytics_service_client import AnalyticsServiceClient
from app.clients.auth_service_client import AuthServiceClient
from app.clients.automation_service_client import AutomationServiceClient
from app.clients.gmb_service_client import GmbServiceClient
from app.clients.instagram_service_client import InstagramServiceClient
from app.clients.notification_service_client import NotificationServiceClient
from app.clients.payment_service_client import PaymentServiceClient
from app.clients.review_service_client import ReviewServiceClient
from app.clients.usage_service_client import UsageServiceClient
from app.clients.webhook_service_client import WebhookServiceClient
from app.clients.whatsapp_service_client import WhatsAppServiceClient
from app.core.config import Settings, get_settings
from app.db.session import database
from app.services.account_deletion_worker_service import AccountDeletionWorkerService
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger

logger = get_logger("admin-service.account_deletion_worker")


def make_webhook_purge(instagram: InstagramServiceClient, whatsapp: WhatsAppServiceClient, webhook: WebhookServiceClient):
    """Saga step `webhook-service`: webhook-service only knows receiving Meta
    account ids, so resolve them from their owning services first (the
    worker's DEPENDS_ON guarantees those services have not purged yet), then
    purge. Ids are passed through, never stored in the step result."""

    async def purge(*, admin_user_id: str, action_id: str, user_id: str) -> dict:
        instagram_ids = await instagram.list_instagram_user_ids(
            admin_user_id=admin_user_id, action_id=action_id, user_id=user_id
        )
        phone_ids = await whatsapp.list_phone_number_ids(admin_user_id=admin_user_id, action_id=action_id, user_id=user_id)
        return await webhook.purge_events(
            admin_user_id=admin_user_id, action_id=action_id,
            instagram_user_ids=instagram_ids, whatsapp_phone_number_ids=phone_ids,
        )

    return purge


def build_service(settings: Settings, *, shutdown: asyncio.Event, instance_id: str) -> AccountDeletionWorkerService:
    auth = AuthServiceClient(settings)
    instagram = InstagramServiceClient(settings)
    whatsapp = WhatsAppServiceClient(settings)
    payment = PaymentServiceClient(settings)
    review = ReviewServiceClient(settings)
    return AccountDeletionWorkerService(
        settings=settings,
        session_factory=database.session_scope,
        auth_client=auth,
        purge_clients={
            "automation-service": AutomationServiceClient(settings).purge_user,
            "webhook-service": make_webhook_purge(instagram, whatsapp, WebhookServiceClient(settings)),
            "instagram-service": instagram.purge_user,
            "whatsapp-service": whatsapp.purge_user,
            "gmb-service": GmbServiceClient(settings).purge_user,
            "review-service": review.stop_review_collection,
            "review-service:historical-retention": review.record_review_data_retention,
            "notification-service": NotificationServiceClient(settings).purge_user,
            "usage-service": UsageServiceClient(settings).purge_user,
            "payment-service:subscription-cancel": payment.cancel_subscriptions_for_deletion,
            "payment-service": payment.purge_user,
            "analytics-service": AnalyticsServiceClient(settings).purge_user,
            "auth-service:avatar-object": auth.purge_avatar_objects,
            "auth-service": auth.purge_user,
        },
        renewal_protection=payment.protect_renewal_for_deletion,
        instance_id=instance_id,
        shutdown=shutdown,
    )


async def run_pass_safely(service: AccountDeletionWorkerService) -> bool:
    """One pass; a failure (DB down, unexpected error) is logged and never
    kills the process. Returns whether the pass did any work."""
    try:
        report = await service.run_once()
    except Exception as exc:  # noqa: BLE001 — a failed pass must not kill the worker
        logger.exception("account_deletion_worker.pass_failed", extra={"error_type": type(exc).__name__})
        return False
    logger.info(
        "account_deletion_worker.pass_complete",
        extra={
            "auto_approved": report.auto_approved,
            "started": report.started,
            "operations_created": report.operations_created,
            "steps_completed": report.steps_completed,
            "steps_failed": report.steps_failed,
            "steps_dead": report.steps_dead,
            "requests_completed": report.requests_completed,
            "alerts": len(report.alerts),
        },
    )
    return report.did_work


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.account-deletion-worker", settings.log_level)
    instance_id = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"

    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _handle_sigterm() -> None:
        logger.info("account_deletion_worker.sigterm_received")
        shutdown.set()

    loop.add_signal_handler(signal.SIGTERM, _handle_sigterm)
    heartbeat_task = asyncio.create_task(run_heartbeat(is_healthy=database.check_connection))
    service = build_service(settings, shutdown=shutdown, instance_id=instance_id)
    logger.info(
        "account_deletion_worker.started",
        extra={
            "instance_id": instance_id,
            "poll_interval_seconds": settings.account_deletion_worker_poll_interval_seconds,
            "lease_seconds": settings.account_deletion_worker_lease_seconds,
            "max_attempts": settings.account_deletion_max_attempts,
        },
    )
    try:
        while not shutdown.is_set():
            did_work = await run_pass_safely(service)
            if not did_work:
                with contextlib.suppress(TimeoutError, asyncio.TimeoutError):  # noqa: UP041
                    await asyncio.wait_for(
                        shutdown.wait(), timeout=settings.account_deletion_worker_poll_interval_seconds
                    )
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
        with contextlib.suppress(Exception):
            await service.mark_stopped()
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await database.dispose()
        logger.info("account_deletion_worker.stopped", extra={"instance_id": instance_id})


if __name__ == "__main__":
    asyncio.run(run_forever())

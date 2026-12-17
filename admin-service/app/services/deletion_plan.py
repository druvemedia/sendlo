"""The ONE account-deletion plan shared by both deletion paths (H1.1a,
2026-11-24).

Before H1 the manual admin hard delete (`USER_HARD_DELETE`,
`user_deletion_service.py`) kept its own 6-step `_SERVICE_ORDER`, which had
drifted from the self-service worker's 14-step `STEP_PLAN`: gmb-service,
webhook-service, review-service (both steps), usage-service, Razorpay
cancellation and analytics-service were never run, and the identity was
deleted even when earlier steps failed. Both paths now take, from here:

  * the step list — `STEP_PLAN` (authoritative, defined next to the worker
    in `account_deletion_worker_service.py`);
  * the ordering rules — `DEPENDS_ON` plus "identity last, only once every
    other step is COMPLETED" (`dependencies_met`);
  * the purge calls — `build_purge_clients(settings)`.

The admin path adds two steps in front:

  * `ADMIN_LOCK_STEP` — the self-service path's equivalent lock is the
    deletion request itself (it sets `users.deletion_requested_at` and revokes
    sessions at submission, days before any cleanup), so the admin lock reuses
    that same restriction instead of inventing a second "deleted" state;
  * `ADMIN_PROPAGATION_STEP` (H1 / H-2) — proves the lock has reached every
    service that gates outbound actions on it: waits, measured from the lock,
    until no process can still be using a snapshot from before it, then
    requires every gated service to report the user RESTRICTED. Only then does
    cleanup start. The wait is the longest `max_staleness_seconds` any API
    process or worker reported plus `PROPAGATION_MARGIN_SECONDS` (audit AD-06):
    a process that can't reach auth-service keeps using its old copy for that
    long, not just until its next refresh.

Every cleanup step depends on both; nothing is cleaned up for an account that
could still act.

H-2 sequencing contract (fail closed). `ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED`
defaults to false, and a disabled gate answers ALLOW. The manual hard delete is
NOT gated by `ACCOUNT_DELETION_ENABLED`, so it can't rely on the runbook rule
"enforcement on before deletion is enabled". `RestrictionGuard.preflight` asks
every gated service (`RESTRICTION_GATED_SERVICES`) before a hard delete starts
and before every retry; any service that is disabled (including a missing
setting), not ready, unreachable or without the probe route stops the
operation before anything happens. The answer covers the service's workers, not
only the API process that gives it (audit AD-03): a required worker that is
disabled, stale, missing or not ready stops the operation too.
"""

import asyncio
import math
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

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
from app.clients.service_client import ServiceClient
from app.clients.whatsapp_service_client import WhatsAppServiceClient
from app.core.config import Settings
from app.models.deletion_operation import STEP_COMPLETED
from app.services.account_deletion_worker_service import DEPENDS_ON, FINAL_STEP, STEP_PLAN, dependencies_met
from sendlo_shared.account_restriction_workers import (
    RESTRICTION_GATED_SERVICES,
    enforcement_problem,
    longest_staleness_seconds,
)
from sendlo_shared.exceptions import AppException, ConflictException
from sendlo_shared.utils import utcnow

PurgeCall = Callable[..., Awaitable[dict]]

#: H1.1b: the admin path's first step — lock the account (no deletion).
ADMIN_LOCK_STEP = "auth-service:deletion-lock"

#: H1 / H-2: the lock has reached every gated service (see module docstring).
ADMIN_PROPAGATION_STEP = "account-restrictions:propagation"

#: Steps that exist only on the admin path, in order, ahead of the shared plan.
ADMIN_PRELUDE: list[str] = [ADMIN_LOCK_STEP, ADMIN_PROPAGATION_STEP]

#: The manual admin hard delete's full plan: lock, propagation, then the shared plan.
ADMIN_STEP_PLAN: list[str] = [*ADMIN_PRELUDE, *STEP_PLAN]

#: Added to the longest staleness before cleanup starts. Covers what the staleness bound itself can't: an action a
#: process had already started when its snapshot expired (one outside HTTP call), and small clock differences between
#: this service, which timed the lock, and the gates.
PROPAGATION_MARGIN_SECONDS = 15.0


def admin_dependencies_met(step_name: str, statuses: dict[str, str]) -> bool:
    """The shared ordering rules plus "nothing before the lock, nothing before
    propagation". `statuses` must hold every step of the operation; a step
    missing from it (an operation created under an older plan) counts as NOT
    completed, so the identity step can never run for an operation that lacks a
    required step."""
    if step_name == ADMIN_LOCK_STEP:
        return True
    if statuses.get(ADMIN_LOCK_STEP) != STEP_COMPLETED:
        return False
    if step_name == ADMIN_PROPAGATION_STEP:
        return True
    if statuses.get(ADMIN_PROPAGATION_STEP) != STEP_COMPLETED:
        return False
    if step_name == FINAL_STEP:
        return all(statuses.get(name) == STEP_COMPLETED for name in ADMIN_STEP_PLAN if name != FINAL_STEP)
    return dependencies_met(step_name, statuses, DEPENDS_ON)


def make_webhook_purge(instagram: InstagramServiceClient, whatsapp: WhatsAppServiceClient, webhook: WebhookServiceClient):
    """Saga step `webhook-service`: webhook-service only knows receiving Meta
    account ids, so resolve them from their owning services first
    (`DEPENDS_ON` guarantees those services have not purged yet), then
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


def build_purge_clients(settings: Settings, *, auth: AuthServiceClient | None = None) -> dict[str, PurgeCall]:
    """Every `STEP_PLAN` step → its purge call. Used by the account-deletion
    worker AND the manual admin hard delete, so the two can't drift."""
    auth = auth or AuthServiceClient(settings)
    instagram = InstagramServiceClient(settings)
    whatsapp = WhatsAppServiceClient(settings)
    payment = PaymentServiceClient(settings)
    review = ReviewServiceClient(settings)
    clients: dict[str, PurgeCall] = {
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
        FINAL_STEP: auth.purge_user,
    }
    missing = [step for step in STEP_PLAN if step not in clients]
    if missing:  # pragma: no cover - guarded by a parity test
        raise ValueError(f"No purge client for deletion steps: {missing}")
    return clients


def build_admin_purge_clients(settings: Settings, *, auth: AuthServiceClient | None = None) -> dict[str, PurgeCall]:
    """The shared clients plus the admin path's lock step."""
    auth = auth or AuthServiceClient(settings)
    return {ADMIN_LOCK_STEP: auth.lock_user_for_deletion, **build_purge_clients(settings, auth=auth)}


# ---------------------------------------------------------------------------------------------------------------------
# H1 / H-2: restriction-enforcement guard
# ---------------------------------------------------------------------------------------------------------------------
class RestrictionEnforcementInactiveException(ConflictException):
    """409: account-restriction enforcement is disabled (or its setting is missing) in a gated service or in one of
    its workers. The hard delete would run without the protection it depends on, so it does not run."""

    error_code = "RESTRICTION_ENFORCEMENT_INACTIVE"


class RestrictionEnforcementUnavailableException(AppException):
    """503: a gated service couldn't confirm its enforcement (unreachable, no probe route, not ready, a worker that is
    stale, missing or not ready, or the user not yet RESTRICTED there). Fail closed; retry later."""

    status_code = 503
    error_code = "RESTRICTION_ENFORCEMENT_UNAVAILABLE"


StatusFetcher = Callable[..., Awaitable[dict]]


def http_status_fetcher(settings: Settings) -> StatusFetcher:
    async def fetch(*, service: str, admin_user_id: str, action_id: str, user_id: str | None) -> dict:
        client = ServiceClient(base_url=getattr(settings, RESTRICTION_GATED_SERVICES[service]), settings=settings)
        result = await client.request(
            "GET", "/api/v1/internal/account-restrictions/status", admin_user_id=admin_user_id, action_id=action_id,
            params={"user_id": user_id} if user_id else None,
        )
        return (result or {}).get("data") or {}

    return fetch


class RestrictionGuard:
    """`preflight`: every gated service must answer `enabled: true, ready: true`
    and confirm the same for each of its required workers (`enforcement_problem`).
    `propagate`: the admin plan's `ADMIN_PROPAGATION_STEP` — after the lock, wait
    until no process can still be using a snapshot from before it (lock time +
    the longest `max_staleness_seconds` reported + `margin`), then require every
    gated service to confirm enforcement again and report the user RESTRICTED."""

    def __init__(
        self,
        *,
        fetch_status: StatusFetcher,
        services: list[str] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], datetime] = utcnow,
        margin_seconds: float = PROPAGATION_MARGIN_SECONDS,
        max_wait_seconds: float = 120.0,
    ) -> None:
        self._fetch = fetch_status
        self._services = list(services if services is not None else RESTRICTION_GATED_SERVICES)
        self._sleep = sleep
        self._clock = clock
        self._margin = margin_seconds
        self._max_wait = max_wait_seconds

    @classmethod
    def from_settings(cls, settings: Settings) -> "RestrictionGuard":
        return cls(fetch_status=http_status_fetcher(settings))

    async def _status(self, service: str, *, admin_user_id: str, action_id: str, user_id: str | None) -> dict:
        try:
            return await self._fetch(service=service, admin_user_id=admin_user_id, action_id=action_id, user_id=user_id)
        except AppException as exc:  # unreachable, 401 (credential mismatch), 404 (probe route missing), 5xx
            raise RestrictionEnforcementUnavailableException(
                f"{service} could not confirm account-restriction enforcement ({exc.error_code}); "
                "the hard delete does not run without it"
            ) from None

    async def _confirmed(self, service: str, *, admin_user_id: str, action_id: str, user_id: str | None) -> dict:
        data = await self._status(service, admin_user_id=admin_user_id, action_id=action_id, user_id=user_id)
        problem = enforcement_problem(service, data)
        if problem is None:
            return data
        if problem.disabled:
            raise RestrictionEnforcementInactiveException(
                f"{problem.message}; a deletion needs it in every gated service and worker")
        raise RestrictionEnforcementUnavailableException(f"{problem.message}; try again shortly")

    async def preflight(self, *, admin_user_id: str, action_id: str) -> dict[str, dict]:
        return {
            service: await self._confirmed(service, admin_user_id=admin_user_id, action_id=action_id, user_id=None)
            for service in self._services
        }

    async def propagate(
        self, *, admin_user_id: str, action_id: str, user_id: str, locked_at: datetime | None, identity_present: bool
    ) -> dict:
        statuses = await self.preflight(admin_user_id=admin_user_id, action_id=action_id)
        if not identity_present:
            # The lock found no identity (already deleted, or never existed): nothing can sign in, and a recently
            # deleted id is kept restricted by auth-service's tombstone. Enforcement is still required (above).
            return {"identity_present": False, "services": sorted(statuses)}
        if locked_at is None:
            raise RestrictionEnforcementUnavailableException("The lock step has no completion time")
        staleness = longest_staleness_seconds(statuses.values())
        if staleness is None:
            raise RestrictionEnforcementUnavailableException(
                "A gated service or worker did not report how stale its restriction snapshot may get")
        window = staleness + self._margin
        if window > self._max_wait:
            raise RestrictionEnforcementUnavailableException(
                f"Restriction propagation window ({window:.0f}s: ACCOUNT_RESTRICTION_MAX_STALENESS_SECONDS plus "
                f"margin) exceeds the {self._max_wait:.0f}s the hard delete waits"
            )
        remaining = (locked_at + timedelta(seconds=window) - self._clock()).total_seconds()
        if remaining > 0:
            await self._sleep(remaining)
        not_restricted = []
        for service in self._services:
            data = await self._confirmed(service, admin_user_id=admin_user_id, action_id=action_id, user_id=user_id)
            if data.get("user_state") != "RESTRICTED":
                not_restricted.append(f"{service}={data.get('user_state')}")
        if not_restricted:
            raise RestrictionEnforcementUnavailableException(
                "The account is not yet restricted everywhere (" + ", ".join(not_restricted) + "); nothing was cleaned up"
            )
        return {"identity_present": True, "services": sorted(statuses), "waited_seconds": math.ceil(max(remaining, 0))}

"""Sendlo V1.1.2 account-deletion worker — one pass of the durable,
database-driven deletion pipeline (docs/audits/ACCOUNT_DELETION_FINAL_AUDIT.md
§4.6, §4.8, §5.4).

Each pass, in order:
1. **Auto-approve** PENDING requests past their 14-day deadline (auth-service,
   DB clock, SKIP LOCKED). A decision only.
2. **Start** APPROVED requests whose 7-day window has closed — APPROVED →
   DELETING, the point of no return, committed in auth-service BEFORE any
   cleanup runs here.
3. **Reconcile**: every DELETING request gets exactly one
   `ACCOUNT_DELETION_REQUEST` operation (unique per request), so a crash
   between step 2 and operation creation is recovered on the next pass.
4. **Execute**: claim operations one at a time (lease + token fencing),
   run each due step, persist the outcome, back off on failure, dead-letter
   after the max attempts.
5. **Confirm**: for operations whose every step is COMPLETED, transition
   the request DELETING → COMPLETED in auth-service (retried until
   confirmed).
6. **Alert + heartbeat**: log PII-free alerts, upsert the heartbeat row.

Restriction-enforcement preflight (H1 / M-B, 2026-11-24): before step 2
(APPROVED → DELETING) and step 4 (cleanup), every account-restriction-gated
service must report its enforcement explicitly enabled and ready
(`restriction_guard.preflight`, the same probe the manual hard delete uses).
Disabled, a missing setting, unreachable, an old deployment without the probe,
401 or 5xx → neither step runs this pass (the request stays APPROVED, an
operation stays where it is), the pass records `restriction:<code>`
(heartbeat error code, alert `RESTRICTION_ENFORCEMENT_UNCONFIRMED`), and the
next pass simply tries again. No propagation wait is needed here: a request
restricts the account at submission, and DELETING can only begin once
`cancel_until = requested_at + 7 days` has passed (DB CHECK + `now() >=
cancel_until` in auth-service), so a gate that reports `ready` holds a snapshot
at most `max_staleness_seconds` old — taken days after the restriction began.

Recovery is always FORWARD: nothing here can move a request out of
DELETING except to COMPLETED, and only when every step is COMPLETED.

Cleanup that has no implementation yet is represented by BLOCKED steps —
never attempted, never marked successful — so an operation (and its
request) cannot complete while that cleanup is outstanding. Since product
decision D6 (2026-11-06) no step is blocked: historical review, customer and
business data is RETAINED (and recorded as such), while the account's access
is removed. A step can therefore end as "deleted", "retained" or
"access_revoked" — never all three claimed at once.
"""

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field

from app.core.config import Settings
from app.models.deletion_operation import (
    OPERATION_BLOCKED,
    OPERATION_COMPLETED,
    OPERATION_IN_PROGRESS,
    OPERATION_NEEDS_ATTENTION,
    STEP_BLOCKED,
    STEP_COMPLETED,
    STEP_DEAD,
    STEP_FAILED,
    STEP_IN_PROGRESS,
    STEP_PENDING,
    DeletionOperationStep,
)
from app.repositories.account_deletion_operation_repository import AccountDeletionOperationRepository
from sendlo_shared.exceptions import AppException, ConflictException
from sendlo_shared.logging import get_logger

logger = get_logger("admin-service.account_deletion_worker")

WORKER_NAME = "account-deletion-worker"
SYSTEM_ACTOR = "system:account-deletion-worker"
FINAL_STEP = "auth-service"

#: Required cleanup that must NOT run yet — each becomes a BLOCKED step that
#: is never attempted and never reported as done, so the operation (and the
#: request) cannot complete while it is outstanding. Empty since D6
#: (2026-11-06): the former `review-service:customer-data` deletion is no
#: longer the requirement (see SUPERSEDED_STEPS). The mechanism stays for any
#: future unimplemented dependency.
BLOCKED_STEPS: dict[str, str] = {}

#: Steps removed from the plan, mapped to their replacement. An unfinished
#: operation created under an older plan still holds the old step row; plan
#: sync removes it — but ONLY if it never ran (BLOCKED or PENDING with zero
#: attempts), so no executed step's history is ever discarded.
SUPERSEDED_STEPS: dict[str, str] = {
    "review-service:customer-data": "review-service:historical-retention",
}

#: Full required step plan, in execution order.
STEP_PLAN: list[str] = [
    "automation-service",
    "webhook-service",  # needs instagram/whatsapp ids → before those purges
    "instagram-service",
    "whatsapp-service",
    "gmb-service",  # D6: access revoked, history retained
    "review-service",  # D6: collection stopped, nothing deleted
    "review-service:historical-retention",  # D6: verify + record retained customer/business data
    "notification-service",
    "usage-service",
    "payment-service:subscription-cancel",
    "payment-service",
    "analytics-service",  # after the steps that publish events about the user
    "auth-service:avatar-object",
    FINAL_STEP,
]

#: Explicit ordering constraints: a step is runnable only once every step it
#: depends on is COMPLETED. `FINAL_STEP` (identity removal) implicitly
#: depends on EVERY other step.
DEPENDS_ON: dict[str, tuple[str, ...]] = {
    # webhook-service resolves the user's Meta account ids from these two
    # services at call time; they must still exist.
    "instagram-service": ("webhook-service",),
    "whatsapp-service": ("webhook-service",),
    # Retention is recorded only once collection has been stopped.
    "review-service:historical-retention": ("review-service",),
    # Never delete billing rows while a mandate could still be live.
    "payment-service": ("payment-service:subscription-cancel",),
    # Cancellation publishes subscription/entitlement events that analytics
    # ingests (user-scoped) — purge analytics after them.
    "analytics-service": ("payment-service:subscription-cancel", "payment-service"),
}

#: Backward-compatible alias (V1.1.2 name).
V1_1_3_DEPENDENCIES = BLOCKED_STEPS

#: Saga step → user-facing data categories (codes defined by auth-service
#: `deletion_copy.CATEGORIES`, which owns the wording). The identity step
#: feeds both the account record and the account's access.
STEP_CATEGORY: dict[str, tuple[str, ...]] = {
    "automation-service": ("automations",),
    "webhook-service": ("messaging_events",),
    "instagram-service": ("instagram",),
    "whatsapp-service": ("whatsapp",),
    "gmb-service": ("google_business_profile",),
    "review-service": ("review_collector",),
    "review-service:historical-retention": ("review_customer_data",),
    "notification-service": ("notifications",),
    "usage-service": ("usage",),
    "payment-service:subscription-cancel": ("billing_mandates",),
    "payment-service": ("billing_records",),
    "analytics-service": ("analytics",),
    "auth-service:avatar-object": ("account",),
    FINAL_STEP: ("account", "account_access"),
}
#: What a category's data becomes once EVERY step behind it is COMPLETED.
#: Anything not listed is deleted.
CATEGORY_OUTCOME: dict[str, str] = {
    "billing_records": "retained",  # legal retention (period: D1, open)
    "review_collector": "retained",  # D6
    "review_customer_data": "retained",  # D6
    "google_business_profile": "retained",  # D6 (credentials destroyed, grant revoked)
    "account_access": "access_revoked",
}
#: Backward-compatible view (V1.1.4 name).
RETAINED_CATEGORIES = frozenset(c for c, o in CATEGORY_OUTCOME.items() if o == "retained")


def summarize_progress(steps: list[DeletionOperationStep]) -> list[dict]:
    """Pure, user-facing per-category state (unit-tested). A category reaches
    its final outcome (`deleted` / `retained` / `access_revoked`) only when
    EVERY step behind it is COMPLETED; `blocked` if any is BLOCKED; `failed`
    if any is DEAD (dead-lettered, needs the team); `in_progress` once any
    has been attempted; otherwise `pending`."""
    by_category: dict[str, list[DeletionOperationStep]] = {}
    for step in steps:
        for code in STEP_CATEGORY.get(step.service, ()):
            by_category.setdefault(code, []).append(step)
    summary = []
    for code, group in by_category.items():
        if any(s.status == STEP_BLOCKED for s in group):
            state = "blocked"
        elif any(s.status == STEP_DEAD for s in group):
            state = "failed"
        elif all(s.status == STEP_COMPLETED for s in group):
            state = CATEGORY_OUTCOME.get(code, "deleted")
        elif any(s.status != STEP_PENDING or (s.attempts or 0) > 0 for s in group):
            state = "in_progress"
        else:
            state = "pending"
        summary.append({"code": code, "state": state})
    return summary

PurgeCall = Callable[..., Awaitable[dict]]
SessionFactory = Callable[[], AbstractAsyncContextManager]


def dependencies_met(step_name: str, statuses: dict[str, str], depends_on: dict[str, tuple[str, ...]]) -> bool:
    """A step may run only once all its prerequisites are COMPLETED. The
    final identity step requires EVERY other step to be COMPLETED."""
    if step_name == FINAL_STEP:
        return all(status == STEP_COMPLETED for name, status in statuses.items() if name != FINAL_STEP)
    return all(statuses.get(dep) == STEP_COMPLETED for dep in depends_on.get(step_name, ()))


def compute_operation_status(
    steps: list[DeletionOperationStep], depends_on: dict[str, tuple[str, ...]] | None = None
) -> str:
    """Pure status rule (unit-tested):
    - COMPLETED only if EVERY step is COMPLETED (BLOCKED never counts);
    - NEEDS_ATTENTION if any step is DEAD (dead letter);
    - IN_PROGRESS while any step can still run or retry (a step only counts
      once its prerequisites are COMPLETED — the final step once every
      other step is);
    - BLOCKED when the only remaining work is blocked or waits on it."""
    depends_on = DEPENDS_ON if depends_on is None else depends_on
    if steps and all(s.status == STEP_COMPLETED for s in steps):
        return OPERATION_COMPLETED
    if any(s.status == STEP_DEAD for s in steps):
        return OPERATION_NEEDS_ATTENTION
    statuses = {s.service: s.status for s in steps}
    runnable = [
        s
        for s in steps
        if s.status in (STEP_PENDING, STEP_IN_PROGRESS, STEP_FAILED) and dependencies_met(s.service, statuses, depends_on)
    ]
    if runnable:
        return OPERATION_IN_PROGRESS
    if any(s.status == STEP_BLOCKED for s in steps):
        return OPERATION_BLOCKED
    return OPERATION_IN_PROGRESS


def classify_error(exc: BaseException) -> str:
    """Error CLASSIFICATION only — never the downstream message text."""
    if isinstance(exc, AppException):
        return exc.error_code[:50]
    return "UNEXPECTED_ERROR"


@dataclass
class PassReport:
    auto_approved: int = 0
    started: int = 0
    operations_created: int = 0
    steps_completed: int = 0
    steps_failed: int = 0
    steps_dead: int = 0
    requests_completed: int = 0
    claims_lost: int = 0
    #: H1 / M-B: "ok", or the error code that stopped DELETING transitions and cleanup this pass.
    restriction_preflight: str | None = None
    notifications_sent: int = 0
    errors: list[str] = field(default_factory=list)
    alerts: list[dict] = field(default_factory=list)

    @property
    def did_work(self) -> bool:
        return any(
            (self.auto_approved, self.started, self.operations_created, self.steps_completed, self.steps_failed,
             self.steps_dead, self.requests_completed)
        )


class _ClaimLost(Exception):
    """Another worker took over this operation (our lease expired)."""


class AccountDeletionWorkerService:
    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: SessionFactory,
        auth_client,
        purge_clients: dict[str, PurgeCall],
        instance_id: str,
        shutdown: asyncio.Event | None = None,
        step_plan: list[str] | None = None,
        dependencies: dict[str, str] | None = None,
        depends_on: dict[str, tuple[str, ...]] | None = None,
        renewal_protection: Callable[..., Awaitable[dict]] | None = None,
        restriction_guard=None,
    ) -> None:
        self._settings = settings
        self._sessions = session_factory
        self._auth = auth_client
        self._purge = purge_clients
        self._instance_id = instance_id
        self._shutdown = shutdown or asyncio.Event()
        self._plan = step_plan if step_plan is not None else STEP_PLAN
        # `dependencies` = BLOCKED steps (name kept from V1.1.2).
        self._dependencies = dependencies if dependencies is not None else BLOCKED_STEPS
        self._depends_on = depends_on if depends_on is not None else DEPENDS_ON
        # payment-service renewal protection (§4.5); None disables the sweep.
        self._renewal_protection = renewal_protection
        # H1 / M-B: `.preflight(admin_user_id=, action_id=)` (`deletion_plan.RestrictionGuard`). None = not configured
        # = fail closed: no DELETING transition and no cleanup until one is wired.
        self._restriction_guard = restriction_guard
        missing = [s for s in self._plan if s not in self._dependencies and s not in self._purge]
        if missing:
            # Fail at startup rather than silently treating a step as done.
            raise ValueError(f"No purge client and no tracked dependency for steps: {missing}")

    # ------------------------------------------------------------------
    # One pass
    # ------------------------------------------------------------------
    async def run_once(self) -> PassReport:
        report = PassReport()
        await self._protect_renewals(report)
        await self._auto_approve(report)
        protected = await self._restriction_preflight(report)
        if protected:
            await self._start_due(report)
        await self._reconcile_deleting(report)
        await self._sync_plans(report)
        if protected:
            await self._execute_operations(report)
        await self._confirm_completions(report)
        await self._dispatch_notifications(report)
        report.alerts = await self.evaluate_alerts(report)
        for alert in report.alerts:
            logger.warning("account_deletion.alert", extra={"alert": alert["code"], "count": alert["count"]})
        await self._beat(report)
        return report

    def _action_id(self) -> str:
        return str(uuid.uuid4())

    async def _restriction_preflight(self, report: PassReport) -> bool:
        """H1 / M-B: True only if every gated service confirms enforcement enabled AND ready. Otherwise nothing
        irreversible runs this pass (see the module docstring); renewal protection, auto-approval and bookkeeping
        still do."""
        if self._restriction_guard is None:
            code = "NOT_CONFIGURED"
            detail = "No restriction guard is wired into the deletion worker"
        else:
            try:
                await self._restriction_guard.preflight(admin_user_id=SYSTEM_ACTOR, action_id=self._action_id())
                report.restriction_preflight = "ok"
                return True
            except Exception as exc:  # noqa: BLE001 — any failure to confirm is a refusal, never a pass
                code = classify_error(exc)
                detail = exc.message if isinstance(exc, AppException) else type(exc).__name__
        report.restriction_preflight = code
        report.errors.append(f"restriction:{code}")
        # Service names and error codes only — no user data is involved in the preflight.
        logger.warning("account_deletion_worker.restriction_preflight_failed", extra={"error_code": code, "detail": detail})
        return False

    async def _open_requests(self, status: str) -> list[dict]:
        items: list[dict] = []
        page = 1
        while True:
            result = await self._auth.list_deletion_requests(
                admin_user_id=SYSTEM_ACTOR, action_id=self._action_id(), page=page, page_size=100, status=status
            )
            batch = result.get("data") or []
            items.extend(batch)
            total = (result.get("metadata") or {}).get("total") or 0
            if page * 100 >= total or not batch:
                return items
            page += 1

    async def _protect_renewals(self, report: PassReport) -> None:
        """Final audit §4.5 — the one billing action allowed BEFORE
        DELETING: for every PENDING/APPROVED request, payment-service
        cancels (verified) only AUTO subscriptions whose next charge would
        fall before the request's deadline + 1 day. Idempotent; runs every
        pass so a renewal date that moves closer is still caught."""
        if self._renewal_protection is None:
            return
        for status in ("PENDING", "APPROVED"):
            try:
                requests = await self._open_requests(status)
            except AppException as exc:
                report.errors.append(f"renewal_protection:{classify_error(exc)}")
                return
            for request in requests:
                if not request.get("user_id"):
                    continue
                renewal_before = (
                    datetime.fromisoformat(request["deadline_at"]) + timedelta(days=1)
                ).isoformat()
                try:
                    await self._renewal_protection(
                        admin_user_id=SYSTEM_ACTOR, action_id=self._action_id(),
                        user_id=request["user_id"], renewal_before=renewal_before,
                    )
                except AppException as exc:
                    report.errors.append(f"renewal_protection:{classify_error(exc)}")
                    logger.warning(
                        "account_deletion_worker.renewal_protection_failed",
                        extra={"deletion_request_id": request["id"], "error_code": classify_error(exc)},
                    )

    async def _sync_plans(self, report: PassReport) -> None:
        """Bring every unfinished operation in line with the CURRENT plan:
        a step that was BLOCKED but now has an implementation becomes
        PENDING, and any plan step missing from an older operation is added
        (BLOCKED if still blocked). Without this, operations created before a
        plan change would wait forever."""
        async with self._sessions() as session:
            changed = await AccountDeletionOperationRepository(session).sync_plan(
                plan=self._plan, blocked=self._dependencies, superseded=SUPERSEDED_STEPS
            )
        if changed:
            logger.info("account_deletion_worker.plans_synced", extra={"operations": changed})

    async def _auto_approve(self, report: PassReport) -> None:
        try:
            approved = await self._auth.auto_approve_due_deletion_requests(
                admin_user_id=SYSTEM_ACTOR, action_id=self._action_id(), limit=self._settings.account_deletion_worker_batch_size
            )
            report.auto_approved = len(approved)
        except AppException as exc:
            report.errors.append(f"auto_approve:{classify_error(exc)}")
            logger.warning("account_deletion_worker.auto_approve_failed", extra={"error_code": classify_error(exc)})

    async def _start_due(self, report: PassReport) -> None:
        try:
            started = await self._auth.start_due_deletion_requests(
                admin_user_id=SYSTEM_ACTOR, action_id=self._action_id(), limit=self._settings.account_deletion_worker_batch_size
            )
        except AppException as exc:
            report.errors.append(f"start_due:{classify_error(exc)}")
            logger.warning("account_deletion_worker.start_due_failed", extra={"error_code": classify_error(exc)})
            return
        report.started = len(started)
        for entry in started:
            await self._ensure_operation(entry["id"], entry.get("user_id"), report)

    async def _reconcile_deleting(self, report: PassReport) -> None:
        """Every DELETING request must have an operation — covers a crash
        between auth's DELETING commit and our insert, and any request
        started by another worker instance."""
        page = 1
        while True:
            try:
                result = await self._auth.list_deletion_requests(
                    admin_user_id=SYSTEM_ACTOR, action_id=self._action_id(), page=page, page_size=100, status="DELETING"
                )
            except AppException as exc:
                report.errors.append(f"reconcile:{classify_error(exc)}")
                logger.warning("account_deletion_worker.reconcile_failed", extra={"error_code": classify_error(exc)})
                return
            items = result.get("data") or []
            for item in items:
                await self._ensure_operation(item["id"], item.get("user_id"), report)
            total = (result.get("metadata") or {}).get("total") or 0
            if page * 100 >= total or not items:
                return
            page += 1

    async def _ensure_operation(self, request_id: str, user_id: str | None, report: PassReport) -> None:
        async with self._sessions() as session:
            repo = AccountDeletionOperationRepository(session)
            if await repo.get_by_request_id(request_id) is not None:
                return
            if user_id is None:
                # The user row is already gone but no operation exists — an
                # anomaly (operation data lost?). Never fabricate one.
                report.errors.append("reconcile:deleting_request_without_user")
                logger.error(
                    "account_deletion_worker.deleting_request_without_operation",
                    extra={"deletion_request_id": request_id},
                )
                return
            steps = [
                (service, STEP_BLOCKED, "DEPENDENCY_NOT_IMPLEMENTED", self._dependencies[service])
                if service in self._dependencies
                else (service, STEP_PENDING, None, None)
                for service in self._plan
            ]
            created = await repo.ensure_operation(deletion_request_id=request_id, user_id=user_id, steps=steps)
        if created is not None:
            report.operations_created += 1
            logger.info(
                "account_deletion_worker.operation_created",
                extra={"deletion_request_id": request_id, "operation_id": str(created)},
            )

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------
    async def _execute_operations(self, report: PassReport) -> None:
        processed: list[uuid.UUID] = []
        while not self._shutdown.is_set() and len(processed) < self._settings.account_deletion_worker_batch_size:
            async with self._sessions() as session:
                claimed = await AccountDeletionOperationRepository(session).claim_next(
                    worker_id=self._instance_id,
                    lease_seconds=self._settings.account_deletion_worker_lease_seconds,
                    exclude=processed,
                )
            if claimed is None:
                return
            operation_id, token = claimed
            processed.append(operation_id)
            try:
                await self._execute(operation_id, token, report)
            except _ClaimLost:
                report.claims_lost += 1
                logger.warning("account_deletion_worker.claim_lost", extra={"operation_id": str(operation_id)})

    async def _execute(self, operation_id: uuid.UUID, token: uuid.UUID, report: PassReport) -> None:
        async with self._sessions() as session:
            repo = AccountDeletionOperationRepository(session)
            operation = await repo.get(operation_id)
            steps = await repo.list_steps(operation_id)
        user_id = operation.target_id
        order = {name: i for i, name in enumerate(self._plan)}
        steps.sort(key=lambda s: order.get(s.service, len(order)))

        for step in steps:
            if self._shutdown.is_set():
                break  # graceful: the current step (if any) already finished and was recorded
            if step.status in (STEP_COMPLETED, STEP_BLOCKED, STEP_DEAD):
                continue
            # Prerequisites are re-read from the DB (a step completed earlier
            # in this same pass counts). The identity step requires every
            # other step COMPLETED — always last.
            if not await self._prerequisites_met(operation_id, step.service):
                continue
            await self._run_step(operation_id, token, step, user_id, operation.action_id, report)

        async with self._sessions() as session:
            repo = AccountDeletionOperationRepository(session)
            final_steps = await repo.list_steps(operation_id)
            status = compute_operation_status(final_steps, self._depends_on)
            if not await repo.set_status(operation_id=operation_id, token=token, status=status):
                raise _ClaimLost()
            await repo.release_claim(operation_id, token)
        await self._push_progress(operation.deletion_request_id, final_steps, report)
        if status == OPERATION_NEEDS_ATTENTION:
            logger.error("account_deletion_worker.operation_dead_letter", extra={"operation_id": str(operation_id)})

    async def _prerequisites_met(self, operation_id: uuid.UUID, step_name: str) -> bool:
        if step_name != FINAL_STEP and not self._depends_on.get(step_name):
            return True
        async with self._sessions() as session:
            steps = await AccountDeletionOperationRepository(session).list_steps(operation_id)
        return dependencies_met(step_name, {s.service: s.status for s in steps}, self._depends_on)

    async def _run_step(
        self,
        operation_id: uuid.UUID,
        token: uuid.UUID,
        step: DeletionOperationStep,
        user_id: str,
        action_id: str,
        report: PassReport,
    ) -> None:
        async with self._sessions() as session:
            repo = AccountDeletionOperationRepository(session)
            if not await repo.renew_claim(operation_id, token):
                raise _ClaimLost()
            attempt = await repo.start_step(step_id=step.id, operation_id=operation_id, token=token)
        if attempt is None:
            return  # not due yet (backoff) — or lost the claim; the next write would detect that

        call = self._purge[step.service]
        try:
            result = await call(admin_user_id=SYSTEM_ACTOR, action_id=action_id, user_id=user_id)
        except Exception as exc:  # noqa: BLE001 — every failure must be recorded, never swallowed as success
            error_code = classify_error(exc)
            async with self._sessions() as session:
                status = await AccountDeletionOperationRepository(session).fail_step(
                    step_id=step.id,
                    operation_id=operation_id,
                    token=token,
                    error_code=error_code,
                    base_seconds=self._settings.account_deletion_retry_base_seconds,
                    max_seconds=self._settings.account_deletion_retry_max_seconds,
                    max_attempts=self._settings.account_deletion_max_attempts,
                )
            if status is None:
                raise _ClaimLost() from exc
            if status == STEP_DEAD:
                report.steps_dead += 1
            else:
                report.steps_failed += 1
            logger.warning(
                "account_deletion_worker.step_failed",
                extra={
                    "operation_id": str(operation_id),
                    "target_service": step.service,
                    "attempt": attempt,
                    "error_code": error_code,
                    "new_status": status,
                },
            )
            return

        async with self._sessions() as session:
            completed = await AccountDeletionOperationRepository(session).complete_step(
                step_id=step.id, operation_id=operation_id, token=token, result=(result or {}).get("data")
            )
        if not completed:
            # The downstream call succeeded but we no longer hold the claim:
            # the new holder will re-run this (idempotent) step and record it.
            raise _ClaimLost()
        report.steps_completed += 1
        logger.info(
            "account_deletion_worker.step_completed",
            extra={"operation_id": str(operation_id), "target_service": step.service, "attempt": attempt},
        )

    # ------------------------------------------------------------------
    # Sendlo V1.1.4: user-visible progress + notification delivery
    # ------------------------------------------------------------------
    async def _push_progress(self, request_id: str | None, steps, report: PassReport) -> None:
        """Best-effort mirror of cleanup progress onto the request, for status
        views. Never affects step state: a failure is recorded and the next
        execution pushes again."""
        if not request_id or not hasattr(self._auth, "put_deletion_progress"):
            return
        try:
            await self._auth.put_deletion_progress(
                admin_user_id=SYSTEM_ACTOR, action_id=self._action_id(), request_id=request_id,
                categories=summarize_progress(steps),
            )
        except AppException as exc:
            report.errors.append(f"progress:{classify_error(exc)}")

    async def _dispatch_notifications(self, report: PassReport) -> None:
        if not hasattr(self._auth, "dispatch_deletion_notifications"):
            return
        try:
            result = await self._auth.dispatch_deletion_notifications(
                admin_user_id=SYSTEM_ACTOR, action_id=self._action_id(),
                limit=self._settings.account_deletion_worker_batch_size,
            )
            report.notifications_sent = int(result.get("sent", 0))
        except AppException as exc:
            report.errors.append(f"notifications:{classify_error(exc)}")

    # ------------------------------------------------------------------
    # Completion confirmation
    # ------------------------------------------------------------------
    async def _confirm_completions(self, report: PassReport) -> None:
        async with self._sessions() as session:
            pending = await AccountDeletionOperationRepository(session).list_completed_unconfirmed(
                limit=self._settings.account_deletion_worker_batch_size
            )
        for operation in pending:
            request_id = operation.deletion_request_id
            try:
                await self._auth.complete_deletion_request(
                    admin_user_id=SYSTEM_ACTOR, action_id=self._action_id(), request_id=request_id
                )
            except ConflictException:
                # Already completed (a previous pass got the 200 but died
                # before recording it)? Confirm from the source of truth.
                try:
                    current = await self._auth.get_deletion_request(
                        admin_user_id=SYSTEM_ACTOR, action_id=self._action_id(), request_id=request_id
                    )
                except AppException as exc:
                    report.errors.append(f"confirm:{classify_error(exc)}")
                    continue
                if (current.get("data") or {}).get("status") != OPERATION_COMPLETED:
                    report.errors.append("confirm:unexpected_request_status")
                    logger.error(
                        "account_deletion_worker.completion_conflict",
                        extra={"deletion_request_id": request_id, "status": (current.get("data") or {}).get("status")},
                    )
                    continue
            except AppException as exc:
                report.errors.append(f"confirm:{classify_error(exc)}")
                logger.warning(
                    "account_deletion_worker.complete_failed",
                    extra={"deletion_request_id": request_id, "error_code": classify_error(exc)},
                )
                continue
            async with self._sessions() as session:
                await AccountDeletionOperationRepository(session).mark_request_completed(operation.id)
            report.requests_completed += 1
            logger.info("account_deletion_worker.request_completed", extra={"deletion_request_id": request_id})

    # ------------------------------------------------------------------
    # Alerts and heartbeat
    # ------------------------------------------------------------------
    async def evaluate_alerts(self, report: PassReport | None = None) -> list[dict]:
        """PII-free alert list, shared with the health endpoint."""
        s = self._settings
        async with self._sessions() as session:
            stats = await AccountDeletionOperationRepository(session).stats(
                lease_seconds=s.account_deletion_worker_lease_seconds,
                stuck_after_seconds=s.account_deletion_stuck_after_seconds,
                overdue_grace_seconds=s.account_deletion_overdue_grace_seconds,
            )
        request_stats = None
        try:
            request_stats = await self._auth.deletion_request_stats(
                admin_user_id=SYSTEM_ACTOR, action_id=self._action_id(),
                start_grace_seconds=s.account_deletion_overdue_grace_seconds,
            )
        except AppException:
            pass
        return build_alerts(stats=stats, request_stats=request_stats, pass_errors=report.errors if report else [])

    async def _beat(self, report: PassReport) -> None:
        error_code = report.errors[0][:50] if report.errors else None
        async with self._sessions() as session:
            await AccountDeletionOperationRepository(session).beat(
                instance_id=self._instance_id, worker_name=WORKER_NAME, pass_completed=True, error_code=error_code
            )

    async def mark_stopped(self) -> None:
        async with self._sessions() as session:
            await AccountDeletionOperationRepository(session).mark_stopped(instance_id=self._instance_id)


def build_alerts(*, stats: dict, request_stats: dict | None, pass_errors: list[str]) -> list[dict]:
    """Alert codes (counts only). Stable codes so log-based alerting can
    match them: `account_deletion.alert` with `alert=<code>`."""
    alerts: list[dict] = []

    def add(code: str, count: int) -> None:
        if count:
            alerts.append({"code": code, "count": count})

    ops, steps = stats["operations"], stats["steps"]
    add("OPERATION_DEAD_LETTER", ops["needs_attention"])
    add("OPERATION_BLOCKED_ON_DEPENDENCY", ops["blocked"])
    add("OPERATION_STALE_CLAIM", ops["stale_claims"])
    add("OPERATION_STUCK", ops["stuck"])
    add("COMPLETION_UNCONFIRMED", ops["completion_unconfirmed"])
    add("STEPS_RETRYING", steps["retrying"])
    if request_stats is None:
        add("REQUEST_STATS_UNAVAILABLE", 1)
    else:
        add("REVIEW_DEADLINE_OVERDUE", request_stats.get("pending_review_overdue", 0))
        add("DELETION_START_OVERDUE", request_stats.get("approved_start_overdue", 0))
        add("NOTIFICATION_DEAD_LETTER", request_stats.get("notifications_dead", 0))
    add("RENEWAL_PROTECTION_FAILED", sum(1 for e in pass_errors if e.startswith("renewal_protection:")))
    add("RESTRICTION_ENFORCEMENT_UNCONFIRMED", sum(1 for e in pass_errors if e.startswith("restriction:")))
    add("WORKER_PASS_ERRORS", len(pass_errors))
    return alerts

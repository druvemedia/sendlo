"""Durable state for the Sendlo V1.1.2 account-deletion worker
(`ACCOUNT_DELETION_REQUEST` operations in `admin.deletion_operations` /
`admin.deletion_operation_steps`, plus `admin.worker_heartbeats`).

Design rules (docs/audits/ACCOUNT_DELETION_FINAL_AUDIT.md §4.6, §5.4):
- Every time comparison uses the DATABASE clock (`now()`): lease expiry,
  backoff due times, staleness. The worker host clock is never consulted.
- One operation per deletion request: the unique index on
  `deletion_request_id` + `INSERT ... ON CONFLICT DO NOTHING`.
- One executor per operation: a claim (`claim_token`, `claimed_at`) is
  taken with `FOR UPDATE SKIP LOCKED`; a claim older than the lease TTL may
  be taken over under a NEW token. Every write made after claiming is
  fenced on the token (`EXISTS ... claim_token = :token`), so a worker that
  lost its lease (paused, partitioned, slow) can never record an outcome.
- A step is marked COMPLETED only by `complete_step`, after the
  downstream call returned success. Failures go to FAILED (retry at a
  DB-clock `next_attempt_at`) or DEAD after the max attempts.

Pure persistence — no service calls. The worker service commits after
every write so state survives the process dying at any point.
"""

import uuid
from datetime import datetime

from sqlalchemy import and_, case, exists, func, literal, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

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
    TYPE_ACCOUNT_DELETION_REQUEST,
    DeletionOperation,
    DeletionOperationStep,
    WorkerHeartbeat,
)

_Op = DeletionOperation
_Step = DeletionOperationStep


def _seconds(n: int):
    return text(f"interval '{int(n)} seconds'")


class AccountDeletionOperationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def db_now(self) -> datetime:
        return await self._session.scalar(select(func.now()))

    # ------------------------------------------------------------------
    # Operation creation (idempotent)
    # ------------------------------------------------------------------
    async def ensure_operation(
        self, *, deletion_request_id: str, user_id: str, steps: list[tuple[str, str, str | None, str | None]]
    ) -> uuid.UUID | None:
        """Create the operation + its steps for a DELETING request, exactly
        once. `steps` is `[(service, status, error_code, error)]`. Returns
        the new operation id, or None if one already existed (a concurrent
        or earlier worker created it). Operation and steps are inserted in
        the caller's single transaction, so a crash leaves neither."""
        operation_id = uuid.uuid4()
        inserted = await self._session.scalar(
            pg_insert(_Op)
            .values(
                id=operation_id,
                type=TYPE_ACCOUNT_DELETION_REQUEST,
                target_id=user_id,
                status=OPERATION_IN_PROGRESS,
                initiated_by_admin_id=None,  # system: the user requested it
                reason="User-initiated account deletion request",
                action_id=str(uuid.uuid4()),
                started_at=func.now(),
                deletion_request_id=deletion_request_id,
            )
            .on_conflict_do_nothing(index_elements=["deletion_request_id"])
            .returning(_Op.id)
        )
        if inserted is None:
            return None
        for service, status, error_code, error in steps:
            self._session.add(
                _Step(operation_id=operation_id, service=service, status=status, error_code=error_code, error=error)
            )
        await self._session.flush()
        return operation_id

    async def sync_plan(
        self, *, plan: list[str], blocked: dict[str, str], superseded: dict[str, str] | None = None
    ) -> int:
        """Upgrade every unfinished ACCOUNT_DELETION_REQUEST operation to
        the current step plan (Sendlo V1.1.3): a BLOCKED step that now has an
        implementation becomes PENDING; a plan step missing from an older
        operation is added (BLOCKED if still blocked). Never touches
        COMPLETED/DEAD/FAILED/IN_PROGRESS steps. A step listed in `superseded`
        (renamed/replaced in the plan) is removed only if it NEVER ran
        (BLOCKED, or PENDING with zero attempts). Serialised across workers by
        a transaction-scoped advisory lock (no duplicate step rows). Returns
        how many operations changed."""
        await self._session.execute(select(func.pg_advisory_xact_lock(func.hashtext("account-deletion-plan-sync"))))
        operation_ids = list(
            await self._session.scalars(
                select(_Op.id).where(_Op.type == TYPE_ACCOUNT_DELETION_REQUEST, _Op.status != OPERATION_COMPLETED)
            )
        )
        changed = 0
        for operation_id in operation_ids:
            existing = {s.service: s for s in await self.list_steps(operation_id)}
            touched = False
            for old_name in (superseded or {}):
                old = existing.get(old_name)
                if old is not None and old_name not in plan and (
                    old.status == STEP_BLOCKED or (old.status == STEP_PENDING and not (old.attempts or 0))
                ):
                    await self._session.delete(old)
                    touched = True
            for name in plan:
                step = existing.get(name)
                if step is None:
                    self._session.add(
                        _Step(
                            operation_id=operation_id,
                            service=name,
                            status=STEP_BLOCKED if name in blocked else STEP_PENDING,
                            error_code="DEPENDENCY_NOT_IMPLEMENTED" if name in blocked else None,
                            error=blocked.get(name),
                        )
                    )
                    touched = True
                elif step.status == STEP_BLOCKED and name not in blocked:
                    step.status, step.error_code, step.error = STEP_PENDING, None, None
                    touched = True
            if touched:
                await self._session.execute(
                    update(_Op)
                    .where(_Op.id == operation_id, _Op.status == OPERATION_BLOCKED)
                    .values(status=OPERATION_IN_PROGRESS, updated_at=func.now())
                    .execution_options(synchronize_session=False)
                )
                changed += 1
        await self._session.flush()
        return changed

    async def get_by_request_id(self, deletion_request_id: str) -> DeletionOperation | None:
        return await self._session.scalar(
            select(_Op).where(_Op.deletion_request_id == deletion_request_id).execution_options(populate_existing=True)
        )

    async def get(self, operation_id: uuid.UUID) -> DeletionOperation | None:
        return await self._session.scalar(
            select(_Op).where(_Op.id == operation_id).execution_options(populate_existing=True)
        )

    async def list_steps(self, operation_id: uuid.UUID) -> list[DeletionOperationStep]:
        stmt = (
            select(_Step)
            .where(_Step.operation_id == operation_id)
            .order_by(_Step.created_at, _Step.service)
            .execution_options(populate_existing=True)
        )
        return list(await self._session.scalars(stmt))

    # ------------------------------------------------------------------
    # Claiming (one executor per operation)
    # ------------------------------------------------------------------
    @staticmethod
    def _has_runnable_step():
        return exists().where(
            _Step.operation_id == _Op.id,
            or_(
                _Step.status.in_([STEP_PENDING, STEP_IN_PROGRESS]),
                and_(_Step.status == STEP_FAILED, _Step.next_attempt_at <= func.now()),
            ),
        )

    async def claim_next(
        self, *, worker_id: str, lease_seconds: int, exclude: list[uuid.UUID]
    ) -> tuple[uuid.UUID, uuid.UUID] | None:
        """Claim one IN_PROGRESS operation that has runnable work and is
        unclaimed or whose claim expired (DB clock). Returns
        `(operation_id, token)`; None if nothing is claimable. A takeover of
        an expired claim always issues a NEW token, fencing out the old
        holder."""
        candidate = (
            select(_Op.id)
            .where(
                _Op.type == TYPE_ACCOUNT_DELETION_REQUEST,
                _Op.status == OPERATION_IN_PROGRESS,
                or_(_Op.claim_token.is_(None), _Op.claimed_at < func.now() - _seconds(lease_seconds)),
                self._has_runnable_step(),
                *([_Op.id.not_in(exclude)] if exclude else []),
            )
            .order_by(_Op.started_at)
            .limit(1)
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )
        token = uuid.uuid4()
        stmt = (
            update(_Op)
            .where(
                _Op.id == candidate,
                # Re-checked on the locked row (READ COMMITTED re-evaluation).
                or_(_Op.claim_token.is_(None), _Op.claimed_at < func.now() - _seconds(lease_seconds)),
            )
            .values(claim_token=token, claimed_at=func.now(), claimed_by=worker_id, updated_at=func.now())
            .returning(_Op.id)
            .execution_options(synchronize_session=False)
        )
        operation_id = await self._session.scalar(stmt)
        return (operation_id, token) if operation_id is not None else None

    async def renew_claim(self, operation_id: uuid.UUID, token: uuid.UUID) -> bool:
        stmt = (
            update(_Op)
            .where(_Op.id == operation_id, _Op.claim_token == token)
            .values(claimed_at=func.now(), updated_at=func.now())
            .returning(_Op.id)
            .execution_options(synchronize_session=False)
        )
        return await self._session.scalar(stmt) is not None

    async def release_claim(self, operation_id: uuid.UUID, token: uuid.UUID) -> bool:
        stmt = (
            update(_Op)
            .where(_Op.id == operation_id, _Op.claim_token == token)
            .values(claim_token=None, claimed_at=None, claimed_by=None, updated_at=func.now())
            .returning(_Op.id)
            .execution_options(synchronize_session=False)
        )
        return await self._session.scalar(stmt) is not None

    @staticmethod
    def _holds(operation_id: uuid.UUID, token: uuid.UUID):
        return exists().where(_Op.id == operation_id, _Op.claim_token == token)

    # ------------------------------------------------------------------
    # Step transitions (fenced on the claim token)
    # ------------------------------------------------------------------
    async def start_step(self, *, step_id: uuid.UUID, operation_id: uuid.UUID, token: uuid.UUID) -> int | None:
        """PENDING / due FAILED / abandoned IN_PROGRESS → IN_PROGRESS,
        incrementing `attempts`. Returns the new attempt number, or None if
        the step is not due or the claim was lost."""
        stmt = (
            update(_Step)
            .where(
                _Step.id == step_id,
                or_(
                    _Step.status.in_([STEP_PENDING, STEP_IN_PROGRESS]),
                    and_(_Step.status == STEP_FAILED, _Step.next_attempt_at <= func.now()),
                ),
                self._holds(operation_id, token),
            )
            .values(
                status=STEP_IN_PROGRESS,
                attempts=_Step.attempts + 1,
                attempted_at=func.now(),
                completed_at=None,
                updated_at=func.now(),
            )
            .returning(_Step.attempts)
            .execution_options(synchronize_session=False)
        )
        return await self._session.scalar(stmt)

    async def complete_step(
        self, *, step_id: uuid.UUID, operation_id: uuid.UUID, token: uuid.UUID, result: dict | None
    ) -> bool:
        """IN_PROGRESS → COMPLETED. The ONLY path to COMPLETED; called only
        after the downstream purge returned success. False = claim lost."""
        stmt = (
            update(_Step)
            .where(_Step.id == step_id, _Step.status == STEP_IN_PROGRESS, self._holds(operation_id, token))
            .values(
                status=STEP_COMPLETED,
                completed_at=func.now(),
                result=result,
                error=None,
                error_code=None,
                next_attempt_at=None,
                updated_at=func.now(),
            )
            .returning(_Step.id)
            .execution_options(synchronize_session=False)
        )
        return await self._session.scalar(stmt) is not None

    async def fail_step(
        self,
        *,
        step_id: uuid.UUID,
        operation_id: uuid.UUID,
        token: uuid.UUID,
        error_code: str,
        base_seconds: int,
        max_seconds: int,
        max_attempts: int,
    ) -> str | None:
        """IN_PROGRESS → FAILED with exponential backoff
        `min(base * 2^(attempts-1), max)` seconds from the DB clock, or → DEAD
        once `attempts >= max_attempts`. Returns the new status, or None if
        the claim was lost. Stores the error CLASSIFICATION only."""
        delay_seconds = func.least(
            literal(base_seconds) * func.power(2, func.greatest(_Step.attempts - 1, 0)), literal(max_seconds)
        )
        is_dead = _Step.attempts >= max_attempts
        stmt = (
            update(_Step)
            .where(_Step.id == step_id, _Step.status == STEP_IN_PROGRESS, self._holds(operation_id, token))
            .values(
                status=case((is_dead, STEP_DEAD), else_=STEP_FAILED),
                next_attempt_at=case(
                    (is_dead, None), else_=func.now() + delay_seconds * text("interval '1 second'")
                ),
                completed_at=func.now(),
                error_code=error_code,
                error=error_code,
                updated_at=func.now(),
            )
            .returning(_Step.status)
            .execution_options(synchronize_session=False)
        )
        return await self._session.scalar(stmt)

    async def set_status(self, *, operation_id: uuid.UUID, token: uuid.UUID, status: str) -> bool:
        """Write the status computed by `compute_operation_status` (fenced
        on the claim token). `completed_at` is set only for COMPLETED."""
        stmt = (
            update(_Op)
            .where(_Op.id == operation_id, _Op.claim_token == token)
            .values(
                status=status,
                completed_at=func.now() if status == OPERATION_COMPLETED else None,
                updated_at=func.now(),
            )
            .returning(_Op.id)
            .execution_options(synchronize_session=False)
        )
        return await self._session.scalar(stmt) is not None

    # ------------------------------------------------------------------
    # Request completion confirmation
    # ------------------------------------------------------------------
    async def list_completed_unconfirmed(self, *, limit: int) -> list[DeletionOperation]:
        stmt = (
            select(_Op)
            .where(
                _Op.type == TYPE_ACCOUNT_DELETION_REQUEST,
                _Op.status == OPERATION_COMPLETED,
                _Op.request_completed_at.is_(None),
            )
            .order_by(_Op.completed_at)
            .limit(limit)
        )
        return list(await self._session.scalars(stmt))

    async def mark_request_completed(self, operation_id: uuid.UUID) -> None:
        await self._session.execute(
            update(_Op)
            .where(_Op.id == operation_id, _Op.status == OPERATION_COMPLETED, _Op.request_completed_at.is_(None))
            .values(request_completed_at=func.now(), updated_at=func.now())
            .execution_options(synchronize_session=False)
        )

    # ------------------------------------------------------------------
    # Manual re-arm (SUPER_ADMIN, via POST /admin/operations/{id}/retry)
    # ------------------------------------------------------------------
    async def rearm_step(self, *, operation_id: uuid.UUID, service: str) -> str | None:
        """DEAD or FAILED → PENDING with a fresh attempt budget, and the
        operation back to IN_PROGRESS so the worker picks it up. Never
        touches COMPLETED (nothing to redo) or BLOCKED (no implementation
        exists — re-arming would be meaningless). Returns the prior status,
        or None if nothing was re-armed."""
        prior = await self._session.scalar(
            select(_Step.status).where(_Step.operation_id == operation_id, _Step.service == service)
        )
        stmt = (
            update(_Step)
            .where(
                _Step.operation_id == operation_id,
                _Step.service == service,
                _Step.status.in_([STEP_DEAD, STEP_FAILED]),
            )
            .values(status=STEP_PENDING, attempts=0, next_attempt_at=None, updated_at=func.now())
            .returning(_Step.id)
            .execution_options(synchronize_session=False)
        )
        if await self._session.scalar(stmt) is None:
            return None
        await self._session.execute(
            update(_Op)
            .where(_Op.id == operation_id, _Op.status.in_([OPERATION_NEEDS_ATTENTION, OPERATION_IN_PROGRESS]))
            .values(status=OPERATION_IN_PROGRESS, updated_at=func.now())
            .execution_options(synchronize_session=False)
        )
        return prior

    # ------------------------------------------------------------------
    # Monitoring (counts only — no user ids, no PII)
    # ------------------------------------------------------------------
    async def stats(self, *, lease_seconds: int, stuck_after_seconds: int, overdue_grace_seconds: int) -> dict:
        is_request_op = _Op.type == TYPE_ACCOUNT_DELETION_REQUEST
        not_terminal = _Op.status != OPERATION_COMPLETED
        ops = (
            await self._session.execute(
                select(
                    func.count().filter(_Op.status == OPERATION_IN_PROGRESS),
                    func.count().filter(_Op.status == OPERATION_BLOCKED),
                    func.count().filter(_Op.status == OPERATION_NEEDS_ATTENTION),
                    func.count().filter(
                        _Op.status == OPERATION_COMPLETED,
                        _Op.request_completed_at.is_(None),
                        _Op.completed_at < func.now() - _seconds(overdue_grace_seconds),
                    ),
                    func.count().filter(
                        _Op.claim_token.is_not(None), _Op.claimed_at < func.now() - _seconds(lease_seconds)
                    ),
                    func.count().filter(not_terminal, _Op.started_at < func.now() - _seconds(stuck_after_seconds)),
                )
                .select_from(_Op)
                .where(is_request_op)
            )
        ).one()
        steps = (
            await self._session.execute(
                select(
                    func.count().filter(_Step.status == STEP_FAILED),
                    func.count().filter(_Step.status == STEP_DEAD),
                    func.count().filter(_Step.status == STEP_BLOCKED),
                    func.count().filter(_Step.status == STEP_IN_PROGRESS),
                )
                .select_from(_Step)
                .join(_Op, _Op.id == _Step.operation_id)
                .where(is_request_op, not_terminal)
            )
        ).one()
        return {
            "operations": {
                "in_progress": ops[0],
                "blocked": ops[1],
                "needs_attention": ops[2],
                "completion_unconfirmed": ops[3],
                "stale_claims": ops[4],
                "stuck": ops[5],
            },
            "steps": {"retrying": steps[0], "dead": steps[1], "blocked": steps[2], "running": steps[3]},
        }

    # ------------------------------------------------------------------
    # Worker heartbeat
    # ------------------------------------------------------------------
    async def beat(
        self, *, instance_id: str, worker_name: str, pass_completed: bool, error_code: str | None = None
    ) -> None:
        values = {"instance_id": instance_id, "worker_name": worker_name, "last_beat_at": func.now(), "stopped_at": None}
        update_values = {"last_beat_at": func.now(), "stopped_at": None, "last_pass_error_code": error_code}
        if pass_completed:
            values["last_pass_completed_at"] = func.now()
            update_values["last_pass_completed_at"] = func.now()
        values["last_pass_error_code"] = error_code
        await self._session.execute(
            pg_insert(WorkerHeartbeat).values(**values).on_conflict_do_update(
                index_elements=["instance_id"], set_=update_values
            )
        )

    async def mark_stopped(self, *, instance_id: str) -> None:
        await self._session.execute(
            update(WorkerHeartbeat)
            .where(WorkerHeartbeat.instance_id == instance_id)
            .values(stopped_at=func.now(), last_beat_at=func.now())
            .execution_options(synchronize_session=False)
        )

    async def list_heartbeats(self, *, worker_name: str, stale_seconds: int, limit: int = 10) -> list[dict]:
        rows = (
            await self._session.execute(
                select(
                    WorkerHeartbeat.instance_id,
                    WorkerHeartbeat.last_beat_at,
                    WorkerHeartbeat.last_pass_completed_at,
                    WorkerHeartbeat.last_pass_error_code,
                    WorkerHeartbeat.stopped_at,
                    (WorkerHeartbeat.last_beat_at < func.now() - _seconds(stale_seconds)).label("stale"),
                )
                .where(WorkerHeartbeat.worker_name == worker_name)
                .order_by(WorkerHeartbeat.last_beat_at.desc())
                .limit(limit)
            )
        ).all()
        return [
            {
                "instance_id": r.instance_id,
                "last_beat_at": r.last_beat_at,
                "last_pass_completed_at": r.last_pass_completed_at,
                "last_pass_error_code": r.last_pass_error_code,
                "stopped_at": r.stopped_at,
                "stale": bool(r.stale),
            }
            for r in rows
        ]

"""Persistence for `AccountDeletionRequest` / `AccountDeletionRequestEvent`.

Every lifecycle transition is ONE conditional `UPDATE ... WHERE id = :id AND
status = :expected AND <DB-clock condition> RETURNING *`
(docs/audits/ACCOUNT_DELETION_FINAL_AUDIT.md §4.8, R1–R3). There is no
read-then-write anywhere on a concurrency-sensitive path:

- Two transactions transitioning the same row are serialised by Postgres'
  row lock. Under READ COMMITTED the loser re-evaluates its WHERE clause
  against the winner's committed row version and updates zero rows.
- Time conditions use `now()` — the database's transaction timestamp —
  never the application or worker host clock.
- A transition that updates zero rows returns `None`; the service layer
  re-reads the row and reports `409` with the current status.

Cancellation (`now() < cancel_until`) and deletion start
(`now() >= cancel_until`) are mutually exclusive on the same clock, so the
two can never both succeed for one request.
"""

import uuid
from datetime import datetime

from sqlalchemy import case, func, insert, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account_deletion_request import (
    AccountDeletionNotification,
    AccountDeletionRequest,
    AccountDeletionRequestEvent,
)
from app.models.enums import OPEN_DELETION_STATUSES, DeletionRequestStatus

_R = AccountDeletionRequest

#: Lifecycle order — the tie-breaker when notifications share a
#: `created_at` (one transaction), so delivery order never depends on it.
_EVENT_RANK = case(
    {"SUBMITTED": 1, "APPROVED": 2, "REJECTED": 3, "CANCELLED": 4, "DELETING": 5, "COMPLETED": 6},
    value=AccountDeletionNotification.event,
    else_=9,
)


class AccountDeletionRequestRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def db_now(self) -> datetime:
        """The database clock — the only clock lifecycle rules use."""
        return await self._session.scalar(select(func.now()))

    # ------------------------------------------------------------------
    # Create
    # ------------------------------------------------------------------
    async def create(
        self,
        *,
        user_id: uuid.UUID,
        channel: str,
        user_reason: str | None,
        notify_email: str | None,
        notify_phone: str | None,
    ) -> AccountDeletionRequest | None:
        """Insert a PENDING request with DB-clock deadlines. Returns `None`
        if the user already has an open request (the partial unique index
        is the source of truth, so two concurrent submissions can never both
        create one). Runs in a SAVEPOINT so a lost uniqueness race leaves the
        caller's transaction usable."""
        stmt = (
            insert(_R)
            .values(
                id=uuid.uuid4(),
                user_id=user_id,
                status=DeletionRequestStatus.PENDING.value,
                channel=channel,
                requested_at=func.now(),
                # Literal SQL so `requested_at`, `cancel_until` and
                # `deadline_at` all derive from the same `now()` (constant
                # within the transaction) — the CHECK constraints require
                # exact 7- and 14-day offsets.
                cancel_until=text("now() + interval '7 days'"),
                deadline_at=text("now() + interval '14 days'"),
                user_reason=user_reason,
                notify_email=notify_email,
                notify_phone=notify_phone,
            )
            .returning(_R)
        )
        try:
            async with self._session.begin_nested():
                return (await self._session.scalars(stmt)).one()
        except IntegrityError:
            return None

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------
    async def get_by_id(self, request_id: uuid.UUID) -> AccountDeletionRequest | None:
        stmt = select(_R).where(_R.id == request_id).execution_options(populate_existing=True)
        return await self._session.scalar(stmt)

    async def get_open_for_user(self, user_id: uuid.UUID) -> AccountDeletionRequest | None:
        stmt = (
            select(_R)
            .where(_R.user_id == user_id, _R.status.in_(OPEN_DELETION_STATUSES))
            .execution_options(populate_existing=True)
        )
        return await self._session.scalar(stmt)

    async def get_latest_for_user(self, user_id: uuid.UUID) -> AccountDeletionRequest | None:
        stmt = (
            select(_R)
            .where(_R.user_id == user_id)
            .order_by(_R.requested_at.desc())
            .limit(1)
            .execution_options(populate_existing=True)
        )
        return await self._session.scalar(stmt)

    async def list_page(
        self, *, offset: int, limit: int, status: str | None = None, user_id: uuid.UUID | None = None
    ) -> tuple[list[AccountDeletionRequest], int]:
        filters = [_R.status == status] if status else []
        if user_id is not None:
            filters.append(_R.user_id == user_id)
        total = int(await self._session.scalar(select(func.count()).select_from(_R).where(*filters)) or 0)
        stmt = select(_R).where(*filters).order_by(_R.requested_at.desc()).offset(offset).limit(limit)
        return list(await self._session.scalars(stmt)), total

    async def list_events(self, request_id: uuid.UUID) -> list[AccountDeletionRequestEvent]:
        stmt = (
            select(AccountDeletionRequestEvent)
            .where(AccountDeletionRequestEvent.request_id == request_id)
            .order_by(AccountDeletionRequestEvent.sequence)
        )
        return list(await self._session.scalars(stmt))

    async def add_event(
        self,
        *,
        request_id: uuid.UUID,
        from_status: str | None,
        to_status: str,
        actor_type: str,
        actor_id: str | None = None,
        reason_code: str | None = None,
    ) -> None:
        self._session.add(
            AccountDeletionRequestEvent(
                request_id=request_id,
                from_status=from_status,
                to_status=to_status,
                actor_type=actor_type,
                actor_id=actor_id,
                reason_code=reason_code,
            )
        )
        await self._session.flush()

    # ------------------------------------------------------------------
    # Conditional transitions (single UPDATE ... RETURNING each)
    # ------------------------------------------------------------------
    async def _transition(self, request_id: uuid.UUID, *conditions, values: dict) -> AccountDeletionRequest | None:
        stmt = (
            update(_R)
            .where(_R.id == request_id, *conditions)
            .values(**values, updated_at=func.now())
            .returning(_R)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        return (await self._session.scalars(stmt)).one_or_none()

    async def cancel(self, request_id: uuid.UUID) -> AccountDeletionRequest | None:
        """PENDING|APPROVED → CANCELLED, only while `now() < cancel_until`."""
        return await self._transition(
            request_id,
            _R.status.in_([DeletionRequestStatus.PENDING.value, DeletionRequestStatus.APPROVED.value]),
            func.now() < _R.cancel_until,
            values={"status": DeletionRequestStatus.CANCELLED.value, "cancelled_at": func.now()},
        )

    async def approve(self, request_id: uuid.UUID, *, admin_id: str) -> AccountDeletionRequest | None:
        """PENDING → APPROVED by a Super Admin, only before `deadline_at`.
        A decision only: deletion still cannot start before `cancel_until`."""
        return await self._transition(
            request_id,
            _R.status == DeletionRequestStatus.PENDING.value,
            func.now() < _R.deadline_at,
            values={
                "status": DeletionRequestStatus.APPROVED.value,
                "approved_at": func.now(),
                "decided_by_admin_id": admin_id,
                "decided_by_system": False,
            },
        )

    async def reject(
        self, request_id: uuid.UUID, *, admin_id: str, reason_code: str, note: str | None
    ) -> AccountDeletionRequest | None:
        """PENDING → REJECTED, only before `deadline_at`. An APPROVED request
        can never be rejected (final audit §4.2)."""
        return await self._transition(
            request_id,
            _R.status == DeletionRequestStatus.PENDING.value,
            func.now() < _R.deadline_at,
            values={
                "status": DeletionRequestStatus.REJECTED.value,
                "rejected_at": func.now(),
                "decided_by_admin_id": admin_id,
                "decided_by_system": False,
                "rejection_reason_code": reason_code,
                "rejection_note": note,
            },
        )

    async def auto_approve_due(self, *, limit: int = 100) -> list[AccountDeletionRequest]:
        """PENDING → APPROVED (system) for every request whose 14-day
        deadline has passed by the DB clock. `FOR UPDATE SKIP LOCKED` so
        concurrent sweepers never double-process (or block on) a row; a row
        a concurrent Super Admin decision is updating is skipped this pass
        and re-examined next pass, where its new status no longer matches."""
        due_ids = (
            select(_R.id)
            .where(_R.status == DeletionRequestStatus.PENDING.value, _R.deadline_at <= func.now())
            .order_by(_R.deadline_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )
        stmt = (
            update(_R)
            .where(_R.id.in_(due_ids), _R.status == DeletionRequestStatus.PENDING.value)
            .values(
                status=DeletionRequestStatus.APPROVED.value,
                approved_at=func.now(),
                decided_by_system=True,
                decided_by_admin_id=None,
                updated_at=func.now(),
            )
            .returning(_R)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        return list(await self._session.scalars(stmt))

    async def start_due(self, *, limit: int = 100) -> list[AccountDeletionRequest]:
        """Batch APPROVED → DELETING for every request whose cancellation
        window has closed by the DB clock (`cancel_until <= now()`) — the
        V1.1.2 worker's entry point. Same conditions as `mark_deleting`,
        plus `FOR UPDATE SKIP LOCKED` so concurrent workers never block on
        or double-start a row. A row a concurrent user cancellation holds is
        skipped this pass; if the cancel commits, the row no longer matches."""
        due_ids = (
            select(_R.id)
            .where(_R.status == DeletionRequestStatus.APPROVED.value, _R.cancel_until <= func.now())
            .order_by(_R.cancel_until)
            .limit(limit)
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )
        stmt = (
            update(_R)
            .where(
                _R.id.in_(due_ids),
                _R.status == DeletionRequestStatus.APPROVED.value,
                _R.cancel_until <= func.now(),
            )
            .values(status=DeletionRequestStatus.DELETING.value, deletion_started_at=func.now(), updated_at=func.now())
            .returning(_R)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        return list(await self._session.scalars(stmt))

    async def complete(self, request_id: uuid.UUID) -> AccountDeletionRequest | None:
        """DELETING → COMPLETED. Only ever called by the deletion worker once
        every required cleanup step of the linked operation has succeeded."""
        return await self._transition(
            request_id,
            _R.status == DeletionRequestStatus.DELETING.value,
            values={"status": DeletionRequestStatus.COMPLETED.value, "completed_at": func.now()},
        )

    async def stats(self, *, start_grace_seconds: int) -> dict[str, int]:
        """PII-free operational counts, judged by the DB clock."""
        grace = text(f"interval '{int(start_grace_seconds)} seconds'")
        pending = _R.status == DeletionRequestStatus.PENDING.value
        approved = _R.status == DeletionRequestStatus.APPROVED.value
        row = (
            await self._session.execute(
                select(
                    func.count().filter(pending),
                    func.count().filter(pending, _R.deadline_at <= func.now()),
                    func.count().filter(approved, _R.cancel_until > func.now()),
                    func.count().filter(approved, _R.cancel_until <= func.now()),
                    func.count().filter(approved, _R.cancel_until <= func.now() - grace),
                    func.count().filter(_R.status == DeletionRequestStatus.DELETING.value),
                ).select_from(_R)
            )
        ).one()
        return {
            "pending": row[0],
            "pending_review_overdue": row[1],
            "approved_awaiting_window": row[2],
            "approved_ready_to_start": row[3],
            "approved_start_overdue": row[4],
            "deleting": row[5],
        }

    # ------------------------------------------------------------------
    # Sendlo V1.1.4: progress + durable notifications
    # ------------------------------------------------------------------
    async def set_progress(self, request_id: uuid.UUID, *, categories: list[dict]) -> bool:
        """Store the worker's PII-free per-category summary. Only while
        DELETING or COMPLETED — progress never exists for a request whose
        deletion has not started."""
        stmt = (
            update(_R)
            .where(
                _R.id == request_id,
                _R.status.in_([DeletionRequestStatus.DELETING.value, DeletionRequestStatus.COMPLETED.value]),
            )
            .values(progress={"categories": categories}, progress_updated_at=func.now(), updated_at=func.now())
            .returning(_R.id)
            .execution_options(synchronize_session=False)
        )
        return await self._session.scalar(stmt) is not None

    async def enqueue_notification(self, request_id: uuid.UUID, event: str) -> None:
        """Called in the SAME transaction as the winning lifecycle UPDATE —
        a transition that lost its race never reaches here. ON CONFLICT DO
        NOTHING: at most one notification per (request, event)."""
        await self._session.execute(
            pg_insert(AccountDeletionNotification)
            .values(id=uuid.uuid4(), request_id=request_id, event=event)
            .on_conflict_do_nothing(constraint="uq_account_deletion_notifications_request_event")
        )

    async def claim_notifications(self, *, limit: int, lease_seconds: int) -> list[AccountDeletionNotification]:
        """Claim due notifications (PENDING, or FAILED past their DB-clock
        retry time, or a claim whose lease expired) with SKIP LOCKED, so two
        dispatchers never send the same one concurrently."""
        n = AccountDeletionNotification
        lease = text(f"interval '{int(lease_seconds)} seconds'")
        due = (
            select(n.id)
            .where(
                n.status.in_(["PENDING", "FAILED"]),
                n.next_attempt_at <= func.now(),
                or_(n.claim_token.is_(None), n.claimed_at < func.now() - lease),
            )
            .order_by(n.created_at, _EVENT_RANK)
            .limit(limit)
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )
        stmt = (
            update(n)
            .where(n.id.in_(due))
            .values(claim_token=func.gen_random_uuid(), claimed_at=func.now(), attempts=n.attempts + 1,
                    updated_at=func.now())
            .returning(n)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        return list(await self._session.scalars(stmt))

    async def finish_notification(
        self,
        notification: AccountDeletionNotification,
        *,
        status: str,
        error_code: str | None = None,
        retry_after_seconds: int | None = None,
    ) -> bool:
        """Record the outcome, fenced on the claim token (a dispatcher whose
        lease expired cannot overwrite a newer outcome)."""
        n = AccountDeletionNotification
        values: dict = {"status": status, "claim_token": None, "claimed_at": None, "last_error_code": error_code,
                        "updated_at": func.now()}
        if status == "SENT":
            values["sent_at"] = func.now()
        if retry_after_seconds is not None:
            values["next_attempt_at"] = func.now() + text(f"interval '{int(retry_after_seconds)} seconds'")
        stmt = (
            update(n)
            .where(n.id == notification.id, n.claim_token == notification.claim_token)
            .values(**values)
            .returning(n.id)
            .execution_options(synchronize_session=False)
        )
        return await self._session.scalar(stmt) is not None

    async def forget_contact(self, request_id: uuid.UUID) -> None:
        """Null the encrypted contact copy once the final notice is out."""
        await self._session.execute(
            update(_R)
            .where(_R.id == request_id)
            .values(notify_email=None, notify_phone=None, updated_at=func.now())
            .execution_options(synchronize_session=False)
        )

    async def notification_stats(self) -> dict[str, int]:
        n = AccountDeletionNotification
        row = (
            await self._session.execute(
                select(
                    func.count().filter(n.status.in_(["PENDING", "FAILED"])),
                    func.count().filter(n.status == "DEAD"),
                ).select_from(n)
            )
        ).one()
        return {"notifications_pending": row[0], "notifications_dead": row[1]}

    async def restriction_snapshot(self, *, tombstone_minutes: int = 0) -> dict:
        """Sendlo V1.1 §5.7: the AUTHORITATIVE restricted set — every user
        with an open (PENDING/APPROVED/DELETING) request, unioned with the
        `users.deletion_requested_at` mirror so a drift between the two can
        only ever restrict more, never less. One statement, one snapshot,
        plus the database clock it was read at.

        H1 / H-1: also unioned with users deleted within the last
        `tombstone_minutes` (`auth.deleted_user_tombstones`, written in the
        identity-deletion transaction). Without it an id left the set the
        instant its row was deleted, while a pre-lock access token for it was
        still valid."""
        stmt = text(
            "SELECT now() AS server_time, COALESCE(array_agg(DISTINCT u.id::text), ARRAY[]::text[]) AS ids FROM ("
            "  SELECT user_id AS id FROM auth.account_deletion_requests"
            "   WHERE status = ANY(:open) AND user_id IS NOT NULL"
            "  UNION SELECT id FROM auth.users WHERE deletion_requested_at IS NOT NULL"
            "  UNION SELECT user_id FROM auth.deleted_user_tombstones"
            "   WHERE deleted_at > now() - make_interval(mins => :tombstone_minutes)"
            ") u"
        )
        row = (
            await self._session.execute(
                stmt, {"open": list(OPEN_DELETION_STATUSES), "tombstone_minutes": int(tombstone_minutes)}
            )
        ).one()
        return {"user_ids": sorted(row.ids or []), "server_time": row.server_time}

    async def list_notifications(self, request_id: uuid.UUID) -> list[AccountDeletionNotification]:
        n = AccountDeletionNotification
        return list(
            await self._session.scalars(select(n).where(n.request_id == request_id).order_by(n.created_at, _EVENT_RANK))
        )

    async def mark_deleting(self, request_id: uuid.UUID) -> AccountDeletionRequest | None:
        """APPROVED → DELETING — the point of no return — only once
        `now() >= cancel_until`. Called by the deletion worker (V1.1.2)
        and must commit BEFORE any cleanup side effect runs (§4.8 R6)."""
        return await self._transition(
            request_id,
            _R.status == DeletionRequestStatus.APPROVED.value,
            func.now() >= _R.cancel_until,
            values={"status": DeletionRequestStatus.DELETING.value, "deletion_started_at": func.now()},
        )

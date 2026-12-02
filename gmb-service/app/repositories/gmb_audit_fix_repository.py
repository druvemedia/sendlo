"""GMB-AUTOFIX-P2: data access for `gmb_audit_fixes` / `gmb_audit_fix_events`.

Ownership on every owner-facing read: `fix.user_id == caller` AND the location still belongs to one of the
caller's Google accounts (same rule as Action Center items). A deleted account's identity is detached by the
account-deletion step, so neither the old user nor a newly registered one can reach its retained fixes.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.gmb_account import GmbAccount
from app.models.gmb_audit_fix import ACTIVE_STATUSES, SOURCE_AI, GmbAuditFix, GmbAuditFixEvent
from app.models.gmb_audit_fix_resolution import GmbAuditFixResolution
from app.models.gmb_location import GmbLocation

#: Same value as `admin_purge_service.DETACHED_GOOGLE_USER_PREFIX` (asserted equal in tests; not imported, to keep
#: the repository free of service imports).
DETACHED_GOOGLE_USER_PREFIX = "deleted-account:"


class GmbAuditFixRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ------------------------------------------------------------------ owner reads
    def _owned(self, user_id: uuid.UUID):
        # A deleted account keeps `user_id` (history is retained, never reassigned — D6) but its Google identity is
        # detached. Its fixes are then reachable by NOBODY, even with a still-unexpired access token.
        return (
            select(GmbAuditFix)
            .join(GmbLocation, GmbLocation.id == GmbAuditFix.gmb_location_id)
            .join(GmbAccount, GmbAccount.id == GmbLocation.gmb_account_id)
            .where(GmbAuditFix.user_id == user_id, GmbAccount.user_id == user_id,
                   ~GmbAccount.google_user_id.startswith(DETACHED_GOOGLE_USER_PREFIX))
        )

    async def get_owned(self, *, fix_id: uuid.UUID, user_id: uuid.UUID, lock: bool = False) -> GmbAuditFix | None:
        stmt = self._owned(user_id).where(GmbAuditFix.id == fix_id).execution_options(populate_existing=True)
        if lock:
            stmt = stmt.with_for_update(of=GmbAuditFix)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def list_owned(self, *, user_id: uuid.UUID, location_id: uuid.UUID, offset: int,
                         limit: int) -> tuple[list[GmbAuditFix], int]:
        base = self._owned(user_id).where(GmbAuditFix.gmb_location_id == location_id)
        total = await self._session.scalar(select(func.count()).select_from(base.subquery()))
        rows = await self._session.scalars(base.order_by(GmbAuditFix.created_at.desc(), GmbAuditFix.id)
                                           .offset(offset).limit(limit))
        return list(rows), int(total or 0)

    async def get_active_for_action(self, action_id: uuid.UUID) -> GmbAuditFix | None:
        return await self._session.scalar(
            select(GmbAuditFix).where(GmbAuditFix.action_id == action_id, GmbAuditFix.status.in_(ACTIVE_STATUSES))
        )

    async def get_by_idempotency(self, *, user_id: uuid.UUID, key: str) -> GmbAuditFix | None:
        return await self._session.scalar(
            select(GmbAuditFix).where(GmbAuditFix.user_id == user_id, GmbAuditFix.idempotency_key == key)
        )

    # ------------------------------------------------------------------ quota
    async def lock_location(self, location_id: uuid.UUID) -> None:
        """Row lock that serialises quota checks for one location (held until the transaction ends)."""
        await self._session.execute(
            select(GmbLocation.id).where(GmbLocation.id == location_id).with_for_update()
        )

    async def try_lock_location_for_claim(self, location_id: uuid.UUID) -> bool:
        """P3.7.2: the worker's per-location claim lock, never waited on. `FOR NO KEY UPDATE` serialises claim
        decisions for one location (and conflicts with `lock_location` above) without blocking inserts whose
        foreign key references the location; `SKIP LOCKED` makes a location another transaction holds a plain
        "not now" (False), tried again next pass — so a claim can never join a lock wait, hence never a deadlock.
        Held until the claim transaction ends; commit, rollback or a dropped connection releases it."""
        return await self._session.scalar(
            select(GmbLocation.id).where(GmbLocation.id == location_id).with_for_update(key_share=True, skip_locked=True)
        ) is not None

    async def try_lock_resource_for_claim(self, canonical_resource: str) -> bool:
        """GMB-AUTOFIX M2.4: the worker's per-Google-profile claim lock, never waited on. A transaction-scoped
        advisory lock on the LIVE canonical resource (`locations/{id}`), so it is the same on every instance, for
        every Sendlo account and location row reaching that profile, and under every resource-key secret version.
        Released when the claim transaction ends (commit, rollback or a dropped connection), or at once when the
        savepoint taking it is rolled back. Transaction-scoped only: safe with a pooled connection (never a
        session-level lock). A hash collision can only make a claim skip a pass. The identifier is a bound
        parameter, never part of the SQL text or a log line."""
        return bool(await self._session.scalar(
            text("SELECT pg_try_advisory_xact_lock(hashtextextended('gmb-fix-resource:' || :resource, 0))"),
            {"resource": canonical_resource}))

    async def count_ai_requests(self, *, location_id: uuid.UUID, since: datetime) -> int:
        return int(await self._session.scalar(
            select(func.count()).select_from(GmbAuditFix).where(
                GmbAuditFix.gmb_location_id == location_id,
                GmbAuditFix.proposal_source == SOURCE_AI,
                GmbAuditFix.ai_requested_at >= since,
            )
        ) or 0)

    # ------------------------------------------------------------------ writes
    async def add(self, fix: GmbAuditFix) -> None:
        self._session.add(fix)
        await self._session.flush()

    async def transition(self, fix: GmbAuditFix, *, to: str, actor: str, code: str | None = None,
                         now: datetime | None = None) -> None:
        """Moves `fix` to `to`, bumps its version and appends one event (no content, ever)."""
        self._session.add(GmbAuditFixEvent(fix_id=fix.id, from_status=fix.status, to_status=to, actor=actor,
                                           code=code))
        fix.status = to
        fix.version = (fix.version or 0) + 1
        if now is not None:
            fix.updated_at = now
        await self._session.flush()

    async def record_created(self, fix: GmbAuditFix, *, actor: str, code: str | None = None) -> None:
        self._session.add(GmbAuditFixEvent(fix_id=fix.id, from_status=None, to_status=fix.status, actor=actor,
                                           code=code))
        await self._session.flush()

    # ------------------------------------------------------------------ retention
    async def clear_expired_content(self, *, now: datetime, limit: int = 500) -> int:
        ids = list(await self._session.scalars(
            select(GmbAuditFix.id).where(GmbAuditFix.content_expires_at <= now, GmbAuditFix.content_cleared_at.is_(None))
            .limit(limit)
        ))
        if not ids:
            return 0
        await self._session.execute(
            update(GmbAuditFix).where(GmbAuditFix.id.in_(ids))
            .values(before_value=None, proposed_value=None, approved_value=None, content_cleared_at=now)
        )
        return len(ids)

    async def delete_expired_metadata(self, *, now: datetime, limit: int = 500, protect=None) -> int:
        """Deletes fixes (and their events) past `metadata_expires_at`, never an active one. GMB-AUTOFIX M2.5: never
        one with a manual resolution or any resolution history (both also refused by the database), nor one
        matching `protect(GmbAuditFix)` — the executor passes its W5 predicate, so a write that may be on Google
        and was never resolved keeps its coordination metadata whatever its age (no release by time)."""
        history = select(GmbAuditFixResolution.id).where(GmbAuditFixResolution.fix_id == GmbAuditFix.id).exists()
        conditions = [GmbAuditFix.metadata_expires_at <= now, GmbAuditFix.status.notin_(ACTIVE_STATUSES),
                      GmbAuditFix.manual_resolution.is_(None), ~history]
        if protect is not None:
            conditions.append(~protect(GmbAuditFix))
        ids = list(await self._session.scalars(select(GmbAuditFix.id).where(*conditions).limit(limit)))
        if not ids:
            return 0
        await self._session.execute(delete(GmbAuditFix).where(GmbAuditFix.id.in_(ids)))  # events cascade
        return len(ids)

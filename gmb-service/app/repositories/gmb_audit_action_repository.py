"""Persistence for `GmbAuditAction` (GMB-AUDIT-5 Action Center).

Ownership on every owner-facing read/write: `action.user_id == user` AND the location still belongs to one of
the user's Google accounts (same chain as `GmbAuditRepository.get_owned`) — anything else is "not found".
Owner writes are CONDITIONAL updates on (status, version), so two racing requests can never both apply.
Worker writes lock the live row (`FOR UPDATE`) and insert with ON CONFLICT DO NOTHING on the live-episode
index, so concurrent follow-ups can never create duplicates. Callers own the commit.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import case, delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import GmbAuditActionStatus as AS, GmbAuditActionVerification as AV
from app.models.gmb_account import GmbAccount
from app.models.gmb_audit_action import GmbAuditAction
from app.models.gmb_location import GmbLocation

#: Owner-facing views (the Action Center tabs).
VIEWS = {
    "open": "Open and in progress (not yet verified fixed)",
    "completed": "Marked done by the owner (not yet verified fixed)",
    "dismissed": "Dismissed by the owner",
    "fixed": "Verified fixed by a later audit",
    "all": "Everything",
}

_SEVERITY_RANK = case(
    {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3, "INFO": 4}, value=GmbAuditAction.severity, else_=9
)


def _view_conditions(view: str) -> list:
    live = GmbAuditAction.verification != AV.VERIFIED_FIXED.value
    return {
        "open": [live, GmbAuditAction.status.in_((AS.OPEN.value, AS.IN_PROGRESS.value))],
        "completed": [live, GmbAuditAction.status == AS.COMPLETED.value],
        "dismissed": [live, GmbAuditAction.status == AS.DISMISSED.value],
        "fixed": [GmbAuditAction.verification == AV.VERIFIED_FIXED.value],
        "all": [],
    }[view]


class GmbAuditActionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def _owned(self, user_id: uuid.UUID):
        return (
            select(GmbAuditAction)
            .join(GmbLocation, GmbLocation.id == GmbAuditAction.gmb_location_id)
            .join(GmbAccount, GmbAccount.id == GmbLocation.gmb_account_id)
            .where(GmbAuditAction.user_id == user_id, GmbAccount.user_id == user_id,
                   GmbAuditAction.expires_at > func.now())
        )

    # ------------------------------------------------------------ owner reads
    async def get_owned(self, *, action_id: uuid.UUID, user_id: uuid.UUID) -> GmbAuditAction | None:
        stmt = self._owned(user_id).where(GmbAuditAction.id == action_id).execution_options(populate_existing=True)
        return await self._session.scalar(stmt)

    async def list_owned(self, *, user_id: uuid.UUID, location_id: uuid.UUID | None, view: str, offset: int,
                         limit: int) -> tuple[list[GmbAuditAction], int]:
        base = self._owned(user_id).where(*_view_conditions(view))
        if location_id is not None:
            base = base.where(GmbAuditAction.gmb_location_id == location_id)
        total = await self._session.scalar(select(func.count()).select_from(base.subquery()))
        rows = await self._session.scalars(
            base.order_by(_SEVERITY_RANK, GmbAuditAction.last_detected_at.desc(), GmbAuditAction.id)
            .offset(offset).limit(limit)
        )
        return list(rows), int(total or 0)

    async def counts_owned(self, *, user_id: uuid.UUID, location_id: uuid.UUID | None) -> dict[str, int]:
        out = {}
        for view in ("open", "completed", "dismissed", "fixed"):
            base = self._owned(user_id).where(*_view_conditions(view))
            if location_id is not None:
                base = base.where(GmbAuditAction.gmb_location_id == location_id)
            out[view] = int(await self._session.scalar(select(func.count()).select_from(base.subquery())) or 0)
        return out

    # ----------------------------------------------------------- owner writes
    async def set_status(self, *, action_id: uuid.UUID, user_id: uuid.UUID, from_status: str, from_version: int,
                         to_status: str, dismiss_reason: str | None) -> bool:
        """Conditional on the status/version the caller saw and on the action not being verified fixed."""
        values: dict = {"status": to_status, "status_changed_at": func.now(), "version": GmbAuditAction.version + 1,
                        "updated_at": func.now()}
        if to_status == AS.COMPLETED.value:
            values["completed_at"] = func.now()
        if to_status == AS.DISMISSED.value:
            values.update(dismissed_at=func.now(), dismiss_reason=dismiss_reason)
        if to_status in (AS.OPEN.value, AS.IN_PROGRESS.value):
            values.update(completed_at=None, dismissed_at=None, dismiss_reason=None)
        stmt = (
            update(GmbAuditAction)
            .where(GmbAuditAction.id == action_id, GmbAuditAction.user_id == user_id,
                   GmbAuditAction.status == from_status, GmbAuditAction.version == from_version,
                   GmbAuditAction.verification != AV.VERIFIED_FIXED.value)
            .values(**values)
            .returning(GmbAuditAction.id)
            .execution_options(synchronize_session=False)
        )
        return (await self._session.execute(stmt)).first() is not None

    # ------------------------------------------------------- worker (follow-up)
    async def lock_live(self, *, user_id: uuid.UUID, location_id: uuid.UUID, check_id: str) -> GmbAuditAction | None:
        stmt = (
            select(GmbAuditAction)
            .where(GmbAuditAction.user_id == user_id, GmbAuditAction.gmb_location_id == location_id,
                   GmbAuditAction.check_id == check_id, GmbAuditAction.verification != AV.VERIFIED_FIXED.value)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return await self._session.scalar(stmt)

    async def latest_verified_at(self, *, user_id: uuid.UUID, location_id: uuid.UUID, check_id: str) -> datetime | None:
        stmt = select(func.max(GmbAuditAction.verified_at)).where(
            GmbAuditAction.user_id == user_id, GmbAuditAction.gmb_location_id == location_id,
            GmbAuditAction.check_id == check_id, GmbAuditAction.verification == AV.VERIFIED_FIXED.value)
        return await self._session.scalar(stmt)

    async def insert_live(self, values: dict) -> bool:
        """Insert a new live action; a concurrent insert of the same episode is a no-op (returns False)."""
        stmt = (
            pg_insert(GmbAuditAction)
            .values(id=uuid.uuid4(), **values)
            .on_conflict_do_nothing(
                index_elements=["user_id", "gmb_location_id", "check_id"],
                index_where=text("verification <> 'VERIFIED_FIXED'"),
            )
            .returning(GmbAuditAction.id)
        )
        return (await self._session.execute(stmt)).first() is not None

    async def update_fields(self, action_id: uuid.UUID, values: dict) -> None:
        await self._session.execute(
            update(GmbAuditAction).where(GmbAuditAction.id == action_id)
            .values(**values, updated_at=func.now()).execution_options(synchronize_session=False)
        )

    # -------------------------------------------------------------- retention
    async def delete_expired(self, *, limit: int = 500) -> int:
        ids = select(GmbAuditAction.id).where(GmbAuditAction.expires_at <= func.now()).limit(limit).scalar_subquery()
        stmt = delete(GmbAuditAction).where(GmbAuditAction.id.in_(ids)).returning(GmbAuditAction.id)
        return len((await self._session.execute(stmt)).all())

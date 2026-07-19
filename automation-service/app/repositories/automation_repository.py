"""Persistence for `Automation`. No keyword-matching logic, no calls to
instagram-service, no Redis (cooldown/trigger counters) — those are
service-layer concerns. This layer only persists whatever it's given.

Callers are responsible for computing `normalized_keyword` (see
`sendlo_shared.validators.normalize_keyword`) before calling `create`/
`save` — this layer just persists whatever it's given.

Optimistic locking: `session.flush()`/`commit()` on a stale `Automation`
(one whose `version` no longer matches the row in the database) raises
`sqlalchemy.orm.exc.StaleDataError`. Callers (the service layer) should
catch that and translate it to `sendlo_shared.exceptions.ConflictException`.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.automation import Automation
from app.models.enums import MatchType, TriggerType


class AutomationRepository:
    """CRUD access to the `automation.automations` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        user_id: uuid.UUID,
        instagram_account_id: uuid.UUID,
        keyword: str,
        normalized_keyword: str,
        message_template: str,
        link: str | None = None,
        match_type: MatchType = MatchType.CONTAINS,
        trigger_type: TriggerType = TriggerType.COMMENT,
        priority: int = 0,
        cooldown_seconds: int = 0,
        max_triggers_per_user: int | None = None,
        dry_run: bool = False,
    ) -> Automation:
        automation = Automation(
            user_id=user_id,
            instagram_account_id=instagram_account_id,
            keyword=keyword,
            normalized_keyword=normalized_keyword,
            message_template=message_template,
            link=link,
            match_type=match_type,
            trigger_type=trigger_type,
            priority=priority,
            cooldown_seconds=cooldown_seconds,
            max_triggers_per_user=max_triggers_per_user,
            dry_run=dry_run,
        )
        self._session.add(automation)
        await self._session.flush()
        return automation

    async def get_by_id(
        self, automation_id: uuid.UUID, *, include_deleted: bool = False
    ) -> Automation | None:
        stmt = select(Automation).where(Automation.id == automation_id)
        if not include_deleted:
            stmt = stmt.where(Automation.deleted_at.is_(None))
        return await self._session.scalar(stmt)

    async def list_for_user(self, user_id: uuid.UUID) -> list[Automation]:
        stmt = (
            select(Automation)
            .where(Automation.user_id == user_id, Automation.deleted_at.is_(None))
            .order_by(Automation.priority.desc(), Automation.created_at)
        )
        return list(await self._session.scalars(stmt))

    async def list_enabled_for_account(self, instagram_account_id: uuid.UUID) -> list[Automation]:
        """Used by `AutomationMatcher`: this account's active rules, priority-ordered."""
        stmt = (
            select(Automation)
            .where(
                Automation.instagram_account_id == instagram_account_id,
                Automation.enabled.is_(True),
                Automation.deleted_at.is_(None),
            )
            .order_by(Automation.priority.desc())
        )
        return list(await self._session.scalars(stmt))

    async def save(self, automation: Automation) -> None:
        """Persist in-place mutations (e.g. a PATCH's partial field updates).

        Distinct from the outbox worker's pattern of one named method per
        state transition (`mark_published`, etc.) — a PATCH can touch any
        subset of a dozen optional fields, so the service layer sets
        attributes directly on the already-loaded `Automation` and calls
        this to flush, rather than this repository growing a
        combinatorial number of single-purpose update methods.

        Refreshes afterward: `updated_at` is server-generated
        (`onupdate=func.now()`), so after `flush()` the in-memory object's
        `updated_at` is stale/expired. Accessing it later (e.g. a response
        schema's `model_validate`) would otherwise trigger an implicit
        lazy-load outside of an awaited context, which async SQLAlchemy
        can't do (`MissingGreenlet`) — confirmed by an API test hitting
        exactly this on `PATCH /automation/{id}`.
        """
        await self._session.flush()
        await self._session.refresh(automation)

    async def soft_delete(self, automation: Automation) -> None:
        automation.deleted_at = datetime.now(timezone.utc)
        await self._session.flush()

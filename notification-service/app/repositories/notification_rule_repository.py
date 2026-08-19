"""Persistence for `NotificationRule`. Pure CRUD."""

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import TriggerType
from app.models.notification_rule import NotificationRule


class NotificationRuleRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, rule_id: uuid.UUID) -> NotificationRule | None:
        return await self._session.get(NotificationRule, rule_id)

    async def create(self, rule: NotificationRule) -> NotificationRule:
        self._session.add(rule)
        await self._session.flush()
        return rule

    async def save(self, rule: NotificationRule) -> None:
        await self._session.flush()
        # `updated_at`'s `onupdate=func.now()` is DB-computed, not known
        # client-side — after an UPDATE flush, SQLAlchemy marks it expired
        # pending a re-SELECT. A synchronous Pydantic response-schema read
        # right after (e.g. `NotificationRuleResponse.model_validate`)
        # can't perform that lazy async re-SELECT itself and raises
        # `MissingGreenlet` — same bug class payment-service's
        # `SubscriptionRepository.save()` already documents and fixes the
        # same way.
        await self._session.refresh(rule)

    async def list_page(
        self, *, offset: int, limit: int, trigger_type: TriggerType | None = None, enabled: bool | None = None
    ) -> tuple[list[NotificationRule], int]:
        """`trigger_type`/`enabled` (Gate 8) are additive — `trigger_type=
        SCHEDULED_CHECK` is what the admin "Scheduled notifications" view
        filters on; every existing caller passes neither and sees
        unchanged behavior."""
        filters = []
        if trigger_type is not None:
            filters.append(NotificationRule.trigger_type == trigger_type)
        if enabled is not None:
            filters.append(NotificationRule.enabled.is_(enabled))
        total = int(
            await self._session.scalar(select(func.count()).select_from(NotificationRule).where(*filters)) or 0
        )
        stmt = (
            select(NotificationRule).where(*filters).order_by(NotificationRule.created_at.desc())
            .offset(offset).limit(limit)
        )
        items = list(await self._session.scalars(stmt))
        return items, total

    async def count_by_trigger_type(self) -> dict[str, int]:
        """Gate 8 dashboard: how many rules of each trigger type exist,
        live point-in-time — mirrors `SubscriptionRepository.count_by_
        status`'s "every enum value present, even at zero" convention."""
        stmt = select(NotificationRule.trigger_type, func.count()).group_by(NotificationRule.trigger_type)
        rows = await self._session.execute(stmt)
        counts = {trigger.value: 0 for trigger in TriggerType}
        for trigger, count in rows.all():
            counts[trigger.value] = int(count)
        return counts

    async def list_enabled_for_trigger(
        self, *, trigger_type: TriggerType, trigger_source: str
    ) -> list[NotificationRule]:
        """The rules engine's own lookup — every enabled rule matching this
        event's `event_name` (EVENT) or this check's identifier
        (SCHEDULED_CHECK)."""
        stmt = select(NotificationRule).where(
            NotificationRule.trigger_type == trigger_type,
            NotificationRule.trigger_source == trigger_source,
            NotificationRule.enabled.is_(True),
        )
        return list(await self._session.scalars(stmt))

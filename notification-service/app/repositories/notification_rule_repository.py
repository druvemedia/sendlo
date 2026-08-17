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

    async def list_page(self, *, offset: int, limit: int) -> tuple[list[NotificationRule], int]:
        total = int(await self._session.scalar(select(func.count()).select_from(NotificationRule)) or 0)
        stmt = select(NotificationRule).order_by(NotificationRule.created_at.desc()).offset(offset).limit(limit)
        items = list(await self._session.scalars(stmt))
        return items, total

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

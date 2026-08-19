"""Rule CRUD (plan §6a) — the data-driven `event/scheduled-check ->
notification_key -> channels[]` mapping admins edit. No business rule
beyond straightforward create/read/update composed from the repository."""

import uuid

from app.models.enums import TriggerType
from app.models.notification_rule import NotificationRule
from app.repositories.notification_rule_repository import NotificationRuleRepository
from sendlo_shared.exceptions import NotFoundException


class NotificationRuleService:
    def __init__(self, *, rule_repo: NotificationRuleRepository) -> None:
        self._rules = rule_repo

    async def create_rule(
        self,
        *,
        notification_key: str,
        trigger_type: TriggerType,
        trigger_source: str,
        channels: list[str],
        condition: dict | None = None,
        enabled: bool = True,
    ) -> NotificationRule:
        return await self._rules.create(
            NotificationRule(
                notification_key=notification_key, trigger_type=trigger_type, trigger_source=trigger_source,
                channels=channels, condition=condition, enabled=enabled,
            )
        )

    async def get_rule(self, rule_id: uuid.UUID) -> NotificationRule:
        rule = await self._rules.get_by_id(rule_id)
        if rule is None:
            raise NotFoundException("Rule not found")
        return rule

    async def list_rules(
        self, *, offset: int, limit: int, trigger_type: TriggerType | None = None, enabled: bool | None = None
    ) -> tuple[list[NotificationRule], int]:
        return await self._rules.list_page(offset=offset, limit=limit, trigger_type=trigger_type, enabled=enabled)

    async def update_rule(
        self,
        *,
        rule_id: uuid.UUID,
        enabled: bool | None = None,
        channels: list[str] | None = None,
        condition: dict | None = None,
        updated_by: uuid.UUID | None = None,
    ) -> NotificationRule:
        rule = await self.get_rule(rule_id)
        if enabled is not None:
            rule.enabled = enabled
        if channels is not None:
            rule.channels = channels
        if condition is not None:
            rule.condition = condition
        if updated_by is not None:
            rule.updated_by = updated_by
        await self._rules.save(rule)
        return rule

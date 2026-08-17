"""The rules engine (plan §4/§7) — turns a matched domain event into
`PENDING` (or `SUPPRESSED`) `notification_deliveries` rows, one per
recipient x channel. Used by `notification-event-consumer`'s handler; the
`SCHEDULED_CHECK` half of the rules engine (plan §7's three "-soon"
pollers) is Gate 6, not built here.

Idempotency is `NotificationDeliveryRepository.create_if_not_duplicate`'s
job (a DB-level partial unique index, defense-in-depth beyond the RabbitMQ
consumer's own Redis lock — see that repository's docstring); this service
never checks for an existing row itself before inserting, by design — the
insert-and-catch-conflict idiom is simpler and race-free under concurrent
redelivery, unlike a check-then-insert.
"""

import uuid
from collections.abc import Callable

from app.core.config import Settings
from app.models.enums import Channel, DeliveryStatus, PreferenceTier, TriggerType
from app.models.notification_delivery import NotificationDelivery
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from app.repositories.notification_preference_repository import NotificationPreferenceRepository
from app.repositories.notification_rule_repository import NotificationRuleRepository
from app.repositories.notification_template_repository import NotificationTemplateRepository
from app.repositories.notification_template_version_repository import NotificationTemplateVersionRepository
from sendlo_shared.event_bus import BaseEvent, WorkflowStepFailedEvent
from sendlo_shared.logging import get_logger

logger = get_logger("notification-service.rules_engine_service")

# One entry per EVENT-type `trigger_source` this service knows how to turn
# into template variables. Deliberately explicit per event type (not a
# generic "dump every field" reflection) — a template's variable allowlist
# (`app/core/variable_allowlist.py`) must always be a subset of what's
# actually extracted here, and keeping extraction explicit makes that
# relationship auditable at a glance.
_VariableExtractor = Callable[[BaseEvent, Settings], dict]


def _extract_workflow_step_failed_variables(event: WorkflowStepFailedEvent, settings: Settings) -> dict:
    return {
        "automation_id": event.automation_id,
        "workflow_id": event.workflow_id,
        "error_message": event.error_message,
        "step_type": event.step_type,
        "attempts": str(event.attempts),
        "dashboard_url": f"{settings.frontend_base_url}/automations/{event.automation_id}",
    }


_VARIABLE_EXTRACTORS: dict[str, _VariableExtractor] = {
    "workflow_step.failed": _extract_workflow_step_failed_variables,
}

# Per-`trigger_source` condition matchers (plan §5's `NotificationRule.
# condition` — "interpreted by that check's own handler code, not a
# generic rule-condition evaluator"). Empty for Gate 2 (the seeded rule has
# no condition); a `trigger_source` with no registered matcher fails
# closed if a rule ever sets a condition on it, rather than silently
# matching everything.
_CONDITION_MATCHERS: dict[str, Callable[[BaseEvent, dict], bool]] = {}


def _matches_condition(event: BaseEvent, trigger_source: str, condition: dict) -> bool:
    matcher = _CONDITION_MATCHERS.get(trigger_source)
    if matcher is None:
        logger.warning(
            "rules_engine_service.condition_without_matcher",
            extra={"trigger_source": trigger_source, "condition": condition},
        )
        return False
    return matcher(event, condition)


_CHANNEL_PREFERENCE_KEY = {Channel.EMAIL: "email", Channel.PUSH: "push", Channel.IN_APP: "in_app", Channel.SMS: "sms"}


class RulesEngineService:
    def __init__(
        self,
        *,
        settings: Settings,
        rule_repo: NotificationRuleRepository,
        template_repo: NotificationTemplateRepository,
        template_version_repo: NotificationTemplateVersionRepository,
        delivery_repo: NotificationDeliveryRepository,
        preference_repo: NotificationPreferenceRepository,
    ) -> None:
        self._settings = settings
        self._rules = rule_repo
        self._templates = template_repo
        self._versions = template_version_repo
        self._deliveries = delivery_repo
        self._preferences = preference_repo

    async def handle_event(self, event: BaseEvent) -> None:
        extractor = _VARIABLE_EXTRACTORS.get(event.event_name)
        raw_user_id = getattr(event, "user_id", None)
        if extractor is None or raw_user_id is None:
            # No rule for this event type can ever produce a renderable
            # delivery without both a known variable extractor and a
            # recipient — nothing to do. Not an error: most events on the
            # consumer's routing-key allowlist have no rule yet (plan §7).
            return
        try:
            recipient_user_id = uuid.UUID(raw_user_id)
        except (ValueError, AttributeError):
            logger.warning(
                "rules_engine_service.malformed_user_id",
                extra={"event_name": event.event_name, "event_id": event.event_id, "user_id": raw_user_id},
            )
            return

        rules = await self._rules.list_enabled_for_trigger(
            trigger_type=TriggerType.EVENT, trigger_source=event.event_name
        )
        if not rules:
            return

        variables = extractor(event, self._settings)

        for rule in rules:
            if rule.condition and not _matches_condition(event, rule.trigger_source, rule.condition):
                continue

            for channel_value in rule.channels:
                channel = Channel(channel_value)
                template = await self._templates.get_by_key_channel(
                    notification_key=rule.notification_key, channel=channel
                )
                if template is None:
                    logger.warning(
                        "rules_engine_service.no_template",
                        extra={"notification_key": rule.notification_key, "channel": channel.value},
                    )
                    continue
                version = await self._versions.get_published_for_template(template.id)
                if version is None:
                    logger.warning(
                        "rules_engine_service.no_published_version",
                        extra={"notification_key": rule.notification_key, "channel": channel.value},
                    )
                    continue

                suppressed = await self._is_suppressed(
                    user_id=recipient_user_id, preference_tier=template.preference_tier, channel=channel
                )
                delivery = NotificationDelivery(
                    notification_key=rule.notification_key,
                    channel=channel,
                    recipient_user_id=recipient_user_id,
                    template_version_id=version.id,
                    triggering_event_id=event.event_id,
                    correlation_id=event.correlation_id,
                    variables=variables,
                    status=DeliveryStatus.SUPPRESSED if suppressed else DeliveryStatus.PENDING,
                )
                created = await self._deliveries.create_if_not_duplicate(delivery)
                logger.info(
                    "rules_engine_service.delivery_created" if created is not None else "rules_engine_service.duplicate_skipped",
                    extra={
                        "notification_key": rule.notification_key, "channel": channel.value,
                        "event_id": event.event_id, "suppressed": suppressed,
                    },
                )

    async def _is_suppressed(self, *, user_id: uuid.UUID, preference_tier: PreferenceTier, channel: Channel) -> bool:
        if preference_tier == PreferenceTier.MANDATORY:
            return False
        preference = await self._preferences.get_for_user(user_id)
        if preference is None:
            # No preference row yet -> the same defaults the row would have
            # if created (marketing_opt_in=False, every optional_channels
            # entry True) — see NotificationPreference's docstring.
            return preference_tier == PreferenceTier.MARKETING
        if preference_tier == PreferenceTier.MARKETING:
            return not preference.marketing_opt_in
        # OPTIONAL
        key = _CHANNEL_PREFERENCE_KEY[channel]
        return not preference.optional_channels.get(key, True)
